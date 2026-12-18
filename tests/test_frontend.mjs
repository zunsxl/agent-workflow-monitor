import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";
import {
  AGENT_RADIUS,
  DESK_SLOTS,
  STUDIO_POI_SPECS,
  StudioNavigator,
  buildStudioObstacles,
  isPointClear,
  isSegmentClear,
  resolveStaticCollisions,
} from "../office3d-nav.js";

const ROOT = fileURLToPath(new URL("../", import.meta.url));
const INDEX_HTML = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");
const APP_JS = fs.readFileSync(path.join(ROOT, "app.js"), "utf8");
const PERSISTENCE_JS = fs.readFileSync(path.join(ROOT, "persistence-pipeline.js"), "utf8");
const OFFICE3D_JS = fs.readFileSync(path.join(ROOT, "office3d.js"), "utf8");
const STYLES_CSS = fs.readFileSync(path.join(ROOT, "styles.css"), "utf8");
const APP_SCRIPT = new vm.Script(APP_JS, { filename: "app.js" });
const PERSISTENCE_SCRIPT = new vm.Script(PERSISTENCE_JS, { filename: "persistence-pipeline.js" });

// ---------- Lightweight HTML-parsing DOM harness for real app.js execution ----------

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"]);

function decodeHtml(s) {
  return String(s)
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
}

function parseAttributes(raw) {
  const attrs = new Map();
  const re = /([A-Za-z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let m;
  while ((m = re.exec(raw))) {
    const name = m[1].toLowerCase();
    const val = m[2] ?? m[3] ?? m[4] ?? "";
    attrs.set(name, decodeHtml(val));
  }
  return attrs;
}

class MiniClassList {
  constructor(el) {
    this.el = el;
  }
  _set() {
    const raw = this.el.getAttribute("class") || "";
    return new Set(raw.split(/\s+/).filter(Boolean));
  }
  _save(set) {
    this.el.setAttribute("class", Array.from(set).join(" "));
  }
  add(...names) {
    const s = this._set();
    for (const n of names) if (n) s.add(n);
    this._save(s);
  }
  remove(...names) {
    const s = this._set();
    for (const n of names) s.delete(n);
    this._save(s);
  }
  contains(name) {
    return this._set().has(name);
  }
  toggle(name, force) {
    const s = this._set();
    const shouldHave = force !== undefined ? Boolean(force) : !s.has(name);
    if (shouldHave) s.add(name);
    else s.delete(name);
    this._save(s);
    return shouldHave;
  }
}

class MiniElement {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
    this.attributes = new Map();
    this.children = [];
    this.parentElement = null;
    this.style = {};
    this._text = "";
    this._value = undefined;
    this._checked = undefined;
    this._listeners = new Map();
    this.scrollTop = 0;
    this.scrollHeight = 400;
    this.scrollWidth = 900;
    this.clientHeight = 400;
    this.clientWidth = 900;
    this.classList = new MiniClassList(this);
    this.dataset = new Proxy(
      {},
      {
        get: (_, prop) => {
          const attr = "data-" + String(prop).replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());
          return this.attributes.get(attr);
        },
        set: (_, prop, val) => {
          const attr = "data-" + String(prop).replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());
          this.attributes.set(attr, String(val));
          return true;
        },
      }
    );
  }

  get id() {
    return this.attributes.get("id") || "";
  }
  set id(v) {
    this.attributes.set("id", String(v));
  }
  get className() {
    return this.attributes.get("class") || "";
  }
  set className(v) {
    this.attributes.set("class", String(v));
  }
  get disabled() {
    return this.attributes.has("disabled");
  }
  set disabled(v) {
    if (v) this.attributes.set("disabled", "");
    else this.attributes.delete("disabled");
  }
  get checked() {
    if (this._checked !== undefined) return this._checked;
    return this.attributes.has("checked");
  }
  set checked(v) {
    this._checked = Boolean(v);
    if (v) this.attributes.set("checked", "");
    else this.attributes.delete("checked");
  }
  get value() {
    if (this._value !== undefined) return this._value;
    if (this.tagName === "SELECT") {
      const opts = this.querySelectorAll("option");
      const sel = opts.find((o) => o.attributes.has("selected")) || opts[0];
      return sel ? sel.value : "";
    }
    if (this.attributes.has("value")) return this.attributes.get("value");
    return this.textContent;
  }
  set value(v) {
    this._value = String(v);
    if (this.tagName === "SELECT") {
      for (const o of this.querySelectorAll("option")) {
        if (o.value === this._value) o.attributes.set("selected", "");
        else o.attributes.delete("selected");
      }
    }
  }
  get src() {
    return this.attributes.get("src") || "";
  }
  set src(v) {
    this.attributes.set("src", String(v));
  }
  get options() {
    return this.querySelectorAll("option");
  }
  get textContent() {
    if (!this.children.length) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  get innerHTML() {
    return this._rawHtml || this.textContent;
  }
  set innerHTML(html) {
    this._rawHtml = String(html ?? "");
    this.children = [];
    this._text = "";
    this._value = undefined;
    parseHtmlInto(this._rawHtml, this, this.ownerDocument);
  }

  getAttribute(name) {
    const k = name.toLowerCase();
    return this.attributes.has(k) ? this.attributes.get(k) : null;
  }
  setAttribute(name, value) {
    this.attributes.set(name.toLowerCase(), String(value));
  }
  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  getBoundingClientRect() {
    return { left: 10, top: 10, right: 210, bottom: 110, width: 200, height: 100 };
  }
  focus() {
    this.ownerDocument.activeElement = this;
  }
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    let stopped = false;
    ev.stopPropagation = () => {
      stopped = true;
    };
    ev.preventDefault = () => {};
    let cur = this;
    while (cur && !stopped) {
      ev.currentTarget = cur;
      const list = cur._listeners.get(ev.type) || [];
      for (const fn of list) fn(ev);
      cur = cur.parentElement;
    }
  }
  click() {
    this.dispatchEvent({ type: "click", target: this });
  }

  matchesSingle(part) {
    // Parse tag, #id, .class, [attr] or [attr="val"]
    let rem = part.trim();
    if (!rem || rem === "*") return true;
    const tagM = rem.match(/^([A-Za-z][A-Za-z0-9-]*)/);
    if (tagM) {
      if (this.tagName !== tagM[1].toUpperCase()) return false;
      rem = rem.slice(tagM[0].length);
    }
    const tokenRe = /#([A-Za-z0-9_-]+)|\.([A-Za-z0-9_-]+)|\[([A-Za-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g;
    let tm;
    while ((tm = tokenRe.exec(rem))) {
      if (tm[1] && this.id !== tm[1]) return false;
      if (tm[2] && !this.classList.contains(tm[2])) return false;
      if (tm[3]) {
        const attrName = tm[3].toLowerCase();
        if (!this.attributes.has(attrName)) return false;
        const expected = tm[4] ?? tm[5] ?? tm[6];
        if (expected !== undefined && this.attributes.get(attrName) !== expected) return false;
      }
    }
    return true;
  }

  matches(selector) {
    return selector.split(",").some((sel) => {
      const chain = sel.trim().split(/\s+/).filter(Boolean);
      if (!chain.length) return false;
      if (!this.matchesSingle(chain[chain.length - 1])) return false;
      let cur = this.parentElement;
      for (let i = chain.length - 2; i >= 0; i--) {
        let found = false;
        while (cur) {
          if (cur.matchesSingle(chain[i])) {
            found = true;
            cur = cur.parentElement;
            break;
          }
          cur = cur.parentElement;
        }
        if (!found) return false;
      }
      return true;
    });
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches(selector)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch.matches(selector)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function parseHtmlInto(html, root, doc) {
  const cleaned = html.replace(/<!--[\s\S]*?-->/g, "");
  const tokenRe = /<(\/)?([A-Za-z][A-Za-z0-9-]*)([^>]*?)(\/)?>|([^<]+)/g;
  const stack = [root];
  let m;
  while ((m = tokenRe.exec(cleaned))) {
    if (m[5] !== undefined) {
      const txt = decodeHtml(m[5]);
      if (txt) stack[stack.length - 1]._text += txt;
      continue;
    }
    const isClose = Boolean(m[1]);
    const tag = m[2].toLowerCase();
    const attrStr = m[3] || "";
    const selfClose = Boolean(m[4]) || VOID_TAGS.has(tag);
    if (isClose) {
      for (let i = stack.length - 1; i > 0; i--) {
        if (stack[i].tagName === tag.toUpperCase()) {
          stack.length = i;
          break;
        }
      }
      continue;
    }
    const el = new MiniElement(tag, doc);
    for (const [k, v] of parseAttributes(attrStr)) {
      el.attributes.set(k, v);
    }
    stack[stack.length - 1].appendChild(el);
    if (!selfClose && tag !== "script" && tag !== "style") {
      stack.push(el);
    }
  }
}

function createMockRuntime(customStateOverrides = {}, fetchInterceptor = null, runtimeOpts = {}) {
  const doc = {
    activeElement: null,
    root: null,
    createElement(tag) {
      return new MiniElement(tag, doc);
    },
    getElementById(id) {
      return doc.root.querySelector(`#${id}`);
    },
    querySelector(sel) {
      return doc.root.querySelector(sel);
    },
    querySelectorAll(sel) {
      return doc.root.querySelectorAll(sel);
    },
  };
  doc.root = new MiniElement("document", doc);
  const htmlWithCsrf = INDEX_HTML.replace(
    "</head>",
    '<meta name="csrf-token" content="test-csrf-token" /></head>'
  );
  parseHtmlInto(htmlWithCsrf, doc.root, doc);
  doc.body = doc.querySelector("body") || doc.root;
  doc.activeElement = doc.body;

  const apiCalls = [];
  const savedOverrides = {
    version: "v0.2.0",
    roles: {},
    sources: {},
  };

  let automationEnabled = false;
  let sharedFiles = [
    {
      name: "harbor-concept.png",
      rel_path: "v0.2.1/harbor-concept.png",
      folder: "v0.2.1",
      ext: "png",
      kind: "image",
      is_image: true,
      url: "/files/v0.2.1/harbor-concept.png",
      size_bytes: 245760,
      mtime: 1797184000,
      mtime_utc: "2026-12-13T18:15:00Z",
    },
    {
      name: "look-lock.pdf",
      rel_path: "look-lock.pdf",
      folder: "",
      ext: "pdf",
      kind: "pdf",
      is_image: false,
      url: "/files/look-lock.pdf",
      size_bytes: 102400,
      mtime: 1797183000,
      mtime_utc: "2026-12-13T18:00:00Z",
    },
  ];
  const automationStages = {
    "PRODUCT-MANAGER": false,
    "SOFTWARE-ARCHITECT": false,
    ORCHESTRATOR: false,
    "STAGE1-GATES": false,
    "REVIEW-DESIGN": false,
    "REVIEW-ART": false,
    "CODE-REVIEW": false,
    "RELEASE-LOCK": false,
  };
  const automationRemediationPasses = {
    "REVIEW-DESIGN": 1,
    "REVIEW-ART": 1,
  };
  let pmMessages = [
    {
      role: "assistant",
      text: "Look-lock deck ready: docs/references/v0.2.0/option-a.png",
      utc: "2026-12-13T00:10:00Z",
      images: [{ path: "docs/references/v0.2.0/option-a.png", label: "option-a" }],
      pdf_versions: ["v0.2.0"],
    },
  ];

  const baseState = () => ({
    server_time_utc: "2026-12-13T00:55:00Z",
    projects: [
      {
        id: "the-winds-of-murim",
        name: "the-winds-of-murim",
        display_name: "zunsxl/the-winds-of-murim",
        path: "/home/andylam/Projects/the-winds-of-murim",
        local_cloned: true,
        active_count: 1,
      },
    ],
    project: {
      id: "the-winds-of-murim",
      name: "the-winds-of-murim",
      display_name: "zunsxl/the-winds-of-murim",
      path: "/home/andylam/Projects/the-winds-of-murim",
      version: "v0.2.0",
      version_source: "github",
      versions: ["v0.2.0"],
      local_cloned: true,
    },
    pipeline: {
      has_pipeline_runner: true,
      orchestrator_toolkit: true,
      has_quality_gates: true,
      has_art_review: true,
      has_code_review: true,
      ue_playtest_config: "Development",
      use_win_mirror: false,
    },
    automation: {
      enabled: automationEnabled,
      running: false,
      stages: { ...automationStages },
      remediation_passes: { ...automationRemediationPasses },
    },
    watchdog: { state: "RUNNING", heartbeat_seq: 12, tick_ms: 420, disk_free_gb: { repo: 800.5 } },
    watchdog_health: { healthy: true, version: "5.1.0", state: "RUNNING", pid_alive: true, stale: false },
    summary: { running: 1, completed: 1, ready: 2, blocked: 0, failed: 0, total: 4 },
    run_overrides: savedOverrides,
    nodes: [
      {
        id: "PRODUCT-MANAGER",
        kind: "pipeline",
        title: "PR #19: Cold Review & Gates (v0.2.0)",
        owner: "Product Manager",
        role_key: "product-manager",
        group_index: 0,
        group_name: "Product Manager",
        status: "ready",
        branch: "v0.2.0-spec",
        depends_on: [],
        runs: [],
        git: { exists: false },
        stage_details: {
          title: "Product Manager Verification Breakdown",
          substeps: [
            { id: "pr-detect", label: "Detect & Grab PR", status: "completed", detail: "PR #19 (v0.2.0-spec)" },
            { id: "cold-review", label: "Cold Review", status: "pending", detail: "Read-only review → PM triage" },
            { id: "gates", label: "Quality Gates", status: "pending", detail: "Product Spec & Art Inventory" },
            { id: "handoff", label: "Architect Handoff", status: "pending", detail: "Handoff to Software Architect" },
          ],
          gates: [],
          metrics: [],
        },
        cold_review_stage: {
          id: "PM-COLD-REVIEW",
          role_key: "pm-cold-review",
          label: "Independent Cold Review (PM)",
          status: "ready",
          provider: savedOverrides.roles["pm-cold-review"]?.provider || "antigravity",
          model: savedOverrides.roles["pm-cold-review"]?.model || "gemini-4-neon",
          thinking: savedOverrides.roles["pm-cold-review"]?.thinking || "high",
          model_source: savedOverrides.sources["pm-cold-review"] || "default",
          runs: [],
        },
      },
      {
        id: "SOFTWARE-ARCHITECT",
        kind: "pipeline",
        title: "Technical Spec, Gates & Cold Review (v0.2.0)",
        owner: "Software Architect",
        role_key: "software-architect",
        provider: savedOverrides.roles["software-architect"]?.provider || "antigravity",
        model: savedOverrides.roles["software-architect"]?.model || "gemini-4-neon",
        thinking: savedOverrides.roles["software-architect"]?.thinking || "high",
        model_source: savedOverrides.sources["software-architect"] || "default",
        group_index: 1,
        group_name: "Software Architect",
        status: "ready",
        branch: "v0.2.0-spec",
        depends_on: ["PRODUCT-MANAGER"],
        brief_rel_path: "v0.2.0/briefs/SOFTWARE-ARCHITECT.md",
        brief_bytes: 1024,
        runs: [{ run_id: "arch-1", rel_path: "v0.2.0/SOFTWARE-ARCHITECT.log", dispatch_utc: "2026-12-13T00:01:00Z", duration_sec: 45, exit_code: 0 }],
        git: { exists: true, dirty_count: 0, commits: [] },
        substeps: [
          { id: "draft", label: "Draft Spec", status: "completed", detail: "1 ticket" },
          { id: "gates", label: "Quality Gates", status: "completed", detail: "RA: PASS · SP: PASS" },
          { id: "cold-review", label: "Cold Review", status: "completed", detail: "Pass 1 · PASS (0 findings)" },
        ],
        architect_details: {
          substeps: [
            { id: "draft", label: "Draft Spec", status: "completed", detail: "1 ticket" },
            { id: "gates", label: "Quality Gates", status: "completed", detail: "RA: PASS · SP: PASS" },
            { id: "cold-review", label: "Cold Review", status: "completed", detail: "Pass 1 · PASS (0 findings)" },
          ],
          gates: [
            { key: "RA", name: "Requirements & Architecture", decision: "PASS", findings: { critical: 0, high: 0, medium: 0, low: 0 } },
            { key: "SP", name: "Security & Privacy", decision: "PASS", findings: { critical: 0, high: 0, medium: 0, low: 0 } },
          ],
          cold_review: { status: "completed", passes: 1, verdict: "PASS", findings: 0, summary: "Clean spec" },
          approval: { status: "completed", pushed: true, delegated_decisions: 1, handoff_note: "Pushed" },
        },
        cold_review_stage: {
          id: "ARCHITECT-COLD-REVIEW",
          role_key: "architect-cold-review",
          label: "Independent Cold Review",
          status: "ready",
          provider: savedOverrides.roles["architect-cold-review"]?.provider || "antigravity",
          model: savedOverrides.roles["architect-cold-review"]?.model || "gemini-4-neon",
          thinking: savedOverrides.roles["architect-cold-review"]?.thinking || "high",
          model_source: savedOverrides.sources["architect-cold-review"] || "default",
          runs: [],
        },
      },
      {
        id: "ORCHESTRATOR",
        kind: "pipeline",
        title: "Execution Pipeline Handoff (v0.2.0)",
        owner: "Orchestrator",
        role_key: "orchestrator",
        provider: "antigravity",
        model: "gemini-4-neon",
        thinking: "high",
        group_index: 2,
        group_name: "Orchestrator",
        status: "running",
        branch: "v0.2.0-impl",
        depends_on: ["SOFTWARE-ARCHITECT"],
        live: { elapsed_sec: 120, idle_sec: 4, fs_idle_sec: 2, attempt: 1, pattern_alerts: [] },
        runs: [],
        git: { exists: true, dirty_count: 1, commits: [] },
      },
      {
        id: "ARCH-001",
        kind: "ticket",
        title: "Core Models & Runtime",
        owner: "Implementer",
        role_key: "implementer",
        provider: "antigravity",
        model: "gemini-4-hydrogen",
        thinking: "high",
        group_index: 3,
        group_name: "Wave 1",
        status: "ready",
        next_wave: true,
        depends_on: ["ORCHESTRATOR"],
        runs: [],
        git: { exists: false },
      },
    ],
    edges: [
      { from: "PRODUCT-MANAGER", to: "SOFTWARE-ARCHITECT", active: false, done: true },
      { from: "SOFTWARE-ARCHITECT", to: "ORCHESTRATOR", active: true, done: false },
      { from: "ORCHESTRATOR", to: "ARCH-001", active: true, done: false },
    ],
    timeline: [
      { time: "2026-12-13T00:05:00Z", ticket: "SOFTWARE-ARCHITECT", role: "software-architect", type: "complete", model: "gemini-4-neon", message: "Technical spec verified" },
    ],
    ticks: [{ seq: 12, time: "2026-12-13T00:54:55Z", active: 1, tick_ms: 420, win: 0 }],
    alerts: ["Sample alert line"],
    processes: [{ pid: 9999, cpu: 2.5, mem: 1.2, cmd: "pi-profile orchestrator" }],
    ...customStateOverrides,
  });

  const modelCatalog = {
    providers: {
      antigravity: ["gemini-4-neon", "gemini-4-hydrogen"],
      "openai-codex": ["gpt-6.3-astra", "gpt-5.4"],
      "google-ai-ultra": ["gemini-2.5-pro"],
    },
    thinking_levels: ["off", "minimal", "low", "medium", "high", "xhigh"],
    defaults: {
      "software-architect": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      "architect-cold-review": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      orchestrator: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      implementer: { provider: "antigravity", model: "gemini-4-hydrogen", thinking: "high" },
    },
  };

  const mockFetch = async (url, opts = {}) => {
    const method = (opts.method || "GET").toUpperCase();
    let body = null;
    if (opts.body !== undefined && opts.body !== null) {
      if (typeof opts.body === "string") {
        try {
          body = JSON.parse(opts.body);
        } catch {
          body = opts.body;
        }
      } else {
        body = opts.body;
      }
    }
    apiCalls.push({ method, url, body, headers: opts.headers || {} });

    if (typeof fetchInterceptor === "function") {
      const intercepted = await fetchInterceptor({ url, method, body, opts, baseState });
      if (intercepted !== undefined) return intercepted;
    }

    if (url.startsWith("/api/state")) {
      return { ok: true, status: 200, json: async () => baseState() };
    }
    if (url.startsWith("/api/models")) {
      return { ok: true, status: 200, json: async () => modelCatalog };
    }
    if (url.startsWith("/api/github/prs")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          repo: "zunsxl/the-winds-of-murim",
          checked_utc: "2026-12-13T00:55:00Z",
          prs: [
            {
              number: 19,
              title: "v0.2.0: Specify Shuangjin Port City",
              branch: "v0.2.0-spec",
              version: "v0.2.0",
              url: "https://github.com/zunsxl/the-winds-of-murim/pull/19",
              head_sha: "abc123",
              pipeline_status: "idle",
              spec_overrides: {},
              has_product_spec: true,
            },
          ],
        }),
      };
    }
    if (url.startsWith("/api/usage")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          providers: [
            { status: "ok", label: "OpenAI Codex (7d)", used_pct: 18, remaining_pct: 82, reset_in_sec: 432000, sublabel: "prolite · 82% left" },
            { status: "ok", label: "Antigravity · Gemini", used_pct: 4, remaining_pct: 96, reset_in_sec: 14400, sublabel: "96% left" },
          ],
          system: [
            { label: "CPU", used_pct: 12, value_text: "12%" },
            { label: "GPU (RTX 5080)", used_pct: 15, value_text: "15%" },
          ],
        }),
      };
    }
    if ((url === "/api/files" || url === "/api/images") && method === "GET") {
      return {
        ok: true,
        status: 200,
        json: async () => ({ dir: "/home/andylam/agent-files", count: sharedFiles.length, files: sharedFiles }),
      };
    }
    if ((url === "/api/files/delete" || url === "/api/images/delete") && method === "POST") {
      sharedFiles = sharedFiles.filter((i) => i.rel_path !== body.rel_path);
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, dir: "/home/andylam/agent-files", count: sharedFiles.length, files: sharedFiles }),
      };
    }
    if ((url.startsWith("/api/files/upload") || url.startsWith("/api/images/upload")) && method === "POST") {
      const qs = new URLSearchParams(url.split("?")[1] || "");
      const name = qs.get("name") || "upload.bin";
      const folder = (qs.get("folder") || "").replace(/^\/+|\/+$/g, "");
      const rel = folder ? `${folder}/${name}` : name;
      const ext = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
      const isImage = ["png", "jpg", "jpeg", "webp", "gif"].includes(ext);
      const entry = {
        name,
        rel_path: rel,
        folder,
        ext,
        kind: isImage ? "image" : ext === "pdf" ? "pdf" : "text",
        is_image: isImage,
        url: `/files/${rel.split("/").map(encodeURIComponent).join("/")}`,
        size_bytes: typeof body?.size === "number" ? body.size : 128,
        mtime: Date.now() / 1000,
        mtime_utc: "2026-12-15T12:00:00Z",
      };
      sharedFiles = [entry, ...sharedFiles];
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          dir: "/home/andylam/agent-files",
          count: sharedFiles.length,
          files: sharedFiles,
          uploaded: { name, rel_path: rel, folder, url: entry.url, size_bytes: entry.size_bytes },
        }),
      };
    }
    if (url === "/api/defaults/models" && method === "POST") {
      if (body.reset) {
        modelCatalog.saved_defaults = {};
        modelCatalog.defaults = JSON.parse(JSON.stringify(modelCatalog.builtin_defaults || modelCatalog.defaults));
      } else if (body.roles) {
        modelCatalog.saved_defaults = { ...(modelCatalog.saved_defaults || {}), ...body.roles };
        modelCatalog.defaults = { ...modelCatalog.defaults, ...body.roles };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          reset: Boolean(body.reset),
          defaults: modelCatalog.defaults,
          builtin_defaults: modelCatalog.builtin_defaults || modelCatalog.defaults,
          saved_defaults: modelCatalog.saved_defaults || {},
          defaults_path: "~/.config/agent-workflow-monitor/default-models.json",
          providers: modelCatalog.providers,
        }),
      };
    }
    if (url === "/api/pipeline/overrides" && method === "POST") {
      savedOverrides.roles[body.role] = { provider: body.provider, model: body.model, thinking: body.thinking };
      savedOverrides.sources[body.role] = "custom";
      return {
        ok: true,
        status: 200,
        json: async () => ({ saved: true, version: body.version, roles: savedOverrides.roles, sources: savedOverrides.sources }),
      };
    }
    if (url === "/api/stage/action" && method === "POST") {
      if (body.action === "reset") {
        const cleared = [];
        const candidates = [];
        if (body.role) candidates.push(body.role);
        if (body.stage_id === "PRODUCT-MANAGER") candidates.push("product-manager", "pm-cold-review");
        if (body.stage_id === "SOFTWARE-ARCHITECT") candidates.push("software-architect", "architect-cold-review");
        if (body.stage_id === "ORCHESTRATOR") candidates.push("orchestrator");
        for (const rk of new Set(candidates)) {
          if (savedOverrides.roles[rk] || savedOverrides.sources[rk]) {
            delete savedOverrides.roles[rk];
            delete savedOverrides.sources[rk];
            cleared.push(rk);
          }
        }
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            reset: true,
            action: "reset",
            stage: body.stage_id,
            cleared_overrides: cleared,
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, action: body.action, stage: body.stage_id, pid: 4242 }) };
    }
    if (url === "/api/automation" && method === "POST") {
      if (body.stage) {
        if (Object.prototype.hasOwnProperty.call(body, "remediation_passes")) {
          automationRemediationPasses[body.stage] = Number(body.remediation_passes);
        }
        if (Object.prototype.hasOwnProperty.call(body, "enabled") || !Object.prototype.hasOwnProperty.call(body, "remediation_passes")) {
          automationStages[body.stage] = Boolean(body.enabled);
          if (body.stage === "PRODUCT-MANAGER") automationEnabled = Boolean(body.enabled);
        }
      } else {
        if (body.remediation_passes && typeof body.remediation_passes === "object") {
          Object.assign(automationRemediationPasses, body.remediation_passes);
        }
        if (Object.prototype.hasOwnProperty.call(body, "enabled")) {
          automationEnabled = Boolean(body.enabled);
          automationStages["PRODUCT-MANAGER"] = automationEnabled;
        }
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          enabled: automationEnabled,
          stages: { ...automationStages },
          remediation_passes: { ...automationRemediationPasses },
        }),
      };
    }
    if (url.startsWith("/api/log")) {
      return { ok: true, status: 200, json: async () => ({ content: "[ARCHITECT-STEP] COLD-REVIEW: pass=1 status=PASS findings=0" }) };
    }
    if (url.startsWith("/api/brief")) {
      return { ok: true, status: 200, json: async () => ({ content: "# Context Packet for SOFTWARE-ARCHITECT" }) };
    }
    if (url.startsWith("/api/pm-chat/send") && method === "POST") {
      pmMessages = [...pmMessages, { role: "user", text: body.message, utc: "2026-12-13T00:56:00Z" }];
      return {
        ok: true,
        status: 200,
        json: async () => ({
          available: true,
          busy: false,
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          messages: pmMessages,
        }),
      };
    }
    if (url.startsWith("/api/pm-chat/reset") && method === "POST") {
      pmMessages = [];
      return {
        ok: true,
        status: 200,
        json: async () => ({
          available: true,
          busy: false,
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          messages: [],
        }),
      };
    }
    if (url.startsWith("/api/projects")) {
      const st = baseState();
      return { ok: true, status: 200, json: async () => ({ projects: st.projects || [st.project] }) };
    }
    if (url.startsWith("/api/persistence/state")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          pipeline: {
            id: "persistence",
            name: "Persistence",
            stages: [
              { id: "orchestrator", index: 1, name: "Orchestrator", short_name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", kind: "orchestrator", status: "idle", verdict: "" },
              { id: "quality-gates", index: 2, name: "Deterministic Quality Gates", short_name: "Quality Gates", skill: "quality-gates/run_gates.py", kind: "gates", status: "idle", verdict: "" },
              { id: "art-reviewer", index: 3, name: "Art Reviewer", short_name: "Art Reviewer", skill: "pi-profile art-reviewer", kind: "review", status: "idle", verdict: "" },
              { id: "code-review", index: 4, name: "Code Review", short_name: "Code Review", skill: "pi-profile code-reviewer", kind: "review", status: "idle", verdict: "" },
              { id: "release", index: 5, name: "Release", short_name: "Release", skill: "Merge PR, Build & GitHub Release", kind: "release", status: "idle", verdict: "" },
            ],
          },
          project: {
            id: "the-winds-of-murim",
            name: "zunsxl/the-winds-of-murim",
            path: "/home/andylam/Projects/the-winds-of-murim",
            local_cloned: true,
          },
          config: {
            thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
            default_thinking: "persistent",
            default_threads: 6,
            min_threads: 1,
            max_threads: 16,
            model: "gpt-6.3-astra",
            pr_title_marker: "[PERSISTENT]",
            pr_poll_interval_seconds: 30,
            skill_available: true,
          },
          active_pr: null,
          pr_watch: {
            enabled: true,
            title_marker: "[PERSISTENT]",
            poll_interval_seconds: 30,
            last_checked_utc: "",
            last_error: "",
            open_matching_prs: [],
            processed_prs: {},
          },
          stages: {
            orchestrator: {
              stage_id: "orchestrator",
              index: 1,
              name: "Orchestrator",
              status: "idle",
              verdict: "",
              elapsed_seconds: 0,
              raw_log_tail: "",
              last_message: "",
            },
          },
          remediations: [],
          runs: [],
        }),
      };
    }
    if (url.startsWith("/api/pm-chat")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          available: true,
          busy: false,
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          messages: pmMessages,
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  const office3dCalls = { created: 0, updates: 0, resetCamera: 0, resize: 0, onSelectAgent: null };
  const winListeners = new Map();
  const storageStore = new Map(Object.entries(runtimeOpts.localStorage || {}));
  const historyCalls = [];
  const windowObj = {
    innerWidth: 1440,
    innerHeight: 900,
    location: { search: runtimeOpts.search || "", pathname: "/" },
    history: {
      replaceState(_state, _title, url) {
        historyCalls.push(String(url));
        const qIdx = String(url).indexOf("?");
        windowObj.location.search = qIdx >= 0 ? String(url).slice(qIdx) : "";
      },
    },
    localStorage: {
      getItem(k) {
        return storageStore.has(k) ? storageStore.get(k) : null;
      },
      setItem(k, v) {
        storageStore.set(String(k), String(v));
      },
      removeItem(k) {
        storageStore.delete(String(k));
      },
    },
    scrollTo() {},
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    dispatchEvent(ev) {
      for (const fn of winListeners.get(ev.type) || []) fn(ev);
    },
    createAgentOffice3D(host, overlay, onSelectAgent) {
      office3dCalls.created++;
      office3dCalls.onSelectAgent = onSelectAgent;
      return {
        updateFromState() {
          office3dCalls.updates++;
        },
        resetCamera() {
          office3dCalls.resetCamera++;
        },
        resize() {
          office3dCalls.resize++;
        },
      };
    },
  };

  const timers = [];
  const intervals = [];
  const sandbox = {
    window: windowObj,
    document: doc,
    fetch: mockFetch,
    URLSearchParams,
    CustomEvent: class CustomEvent {
      constructor(type, init = {}) {
        this.type = type;
        this.detail = init.detail;
      }
    },
    console,
    setTimeout: (fn) => {
      timers.push(fn);
      return timers.length;
    },
    clearTimeout() {},
    setInterval: (fn, ms) => {
      intervals.push({ fn, ms });
      return intervals.length;
    },
    clearInterval() {},
    requestAnimationFrame: (fn) => fn(),
    encodeURIComponent,
    decodeURIComponent,
    Math,
    Date,
    JSON,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Promise,
  };
  sandbox.globalThis = sandbox;

  vm.createContext(sandbox);
  PERSISTENCE_SCRIPT.runInContext(sandbox);
  APP_SCRIPT.runInContext(sandbox);

  async function flush() {
    for (let i = 0; i < 8; i++) await new Promise((r) => setImmediate(r));
  }

  return { doc, windowObj, apiCalls, office3dCalls, savedOverrides, storageStore, historyCalls, intervals, flush };
}

// ---------- Component Tests ----------

test("HTML/CSS/JS structural integrity and removal of top-right PM Chat button and Agent Hub", () => {
  // 1. PM chat top-right button and Agent Hub feature must be removed everywhere
  assert.doesNotMatch(INDEX_HTML, /id="btn-pm-chat"/);
  assert.doesNotMatch(APP_JS, /getElementById\("btn-pm-chat"\)/);
  assert.doesNotMatch(STYLES_CSS, /#btn-pm-chat|\.btn-pm-chat/);
  assert.doesNotMatch(INDEX_HTML, /id="agent-hub-view"|id="page-switch"/);
  assert.doesNotMatch(APP_JS, /\/api\/agent-chat|agent-hub-view|page-switch/);
  assert.doesNotMatch(STYLES_CSS, /\.agent-hub-view|\.page-switch|\.hub-slash-menu/);
  assert.doesNotMatch(INDEX_HTML, /data-mode="audits"|id="audits-view"/);
  assert.doesNotMatch(APP_JS, /getElementById\("audits-view"\)|renderAuditsView/);
  assert.doesNotMatch(STYLES_CSS, /\.audits-view|\.audits-shell/);

  // 2. Every static getElementById in app.js (excluding dynamically rendered ones) exists in index.html
  const dynamicIds = new Set([
    "btn-start-pipeline",
    "btn-stop-pipeline",
    "btn-insp-open-pm",
    "insp-log-box",
    "btn-refresh-usage",
    "pr-picker-select",
  ]);
  const idMatches = [...APP_JS.matchAll(/document\.getElementById\("([^"]+)"\)/g)].map((m) => m[1]);
  assert.ok(idMatches.length > 20, "Expected static element lookups in app.js");
  for (const id of new Set(idMatches)) {
    if (dynamicIds.has(id)) {
      assert.ok(APP_JS.includes(`id="${id}"`), `Dynamic #${id} must be rendered in app.js`);
      continue;
    }
    assert.ok(INDEX_HTML.includes(`id="${id}"`), `Missing #${id} in index.html (referenced by app.js)`);
  }

  // 3. Index has Three.js importmap + module script for office3d.js + app.js
  assert.match(INDEX_HTML, /<script type="importmap">/);
  assert.match(INDEX_HTML, /<script type="module" src="\/office3d\.js"><\/script>/);
  assert.match(INDEX_HTML, /<script src="\/app\.js"><\/script>/);

  // 4. CSS balanced braces & key dark-mode / component classes exist
  const opens = (STYLES_CSS.match(/\{/g) || []).length;
  const closes = (STYLES_CSS.match(/\}/g) || []).length;
  assert.equal(opens, closes, "Unbalanced braces in styles.css");
  for (const cls of [".delegation-view", ".office3d-stage", ".glass-hud", ".cold-review-subpanel", ".pm-chat-drawer", ".dag-scroll"]) {
    assert.ok(STYLES_CSS.includes(cls), `Missing ${cls} in styles.css`);
  }
});

test("office3d.js syntax, 9 role agents, dark twilight palette, and ready event", () => {
  execFileSync(process.execPath, ["--check", path.join(ROOT, "office3d.js")]);
  execFileSync(process.execPath, ["--check", path.join(ROOT, "office3d-nav.js")]);
  execFileSync(process.execPath, ["--check", path.join(ROOT, "app.js")]);

  for (const role of [
    "product-manager",
    "software-architect",
    "orchestrator",
    "implementer",
    "technical-artist",
    "character-artist",
    "designer",
    "art-reviewer",
    "code-reviewer",
  ]) {
    assert.ok(OFFICE3D_JS.includes(role), `office3d.js missing role visual: ${role}`);
  }
  assert.match(OFFICE3D_JS, /0x151e30/);
  assert.match(OFFICE3D_JS, /window\.createAgentOffice3D\s*=/);
  assert.match(OFFICE3D_JS, /new CustomEvent\("office3d-ready"\)/);

  // Every relative ./module.js imported by office3d.js must exist on disk AND be served by server.py
  const serverPy = fs.readFileSync(path.join(ROOT, "server.py"), "utf8");
  const localImports = [...OFFICE3D_JS.matchAll(/from\s+["']\.\/([^"']+)["']/g)].map((m) => m[1]);
  assert.ok(localImports.includes("office3d-nav.js"), "Expected office3d.js to import ./office3d-nav.js");
  for (const modFile of localImports) {
    assert.ok(fs.existsSync(path.join(ROOT, modFile)), `Missing imported module on disk: ${modFile}`);
    assert.ok(serverPy.includes(`"/${modFile}"`), `server.py must serve /${modFile} so browser ES module imports succeed`);
  }
});

test("Boot, Topbar, Hub Strip, Usage Strip, and PR Launch Bar components", async () => {
  const { doc, apiCalls, office3dCalls, flush } = createMockRuntime();
  await flush();

  assert.equal(doc.getElementById("btn-pm-chat"), null);
  assert.equal(doc.getElementById("project-name").textContent, "zunsxl/the-winds-of-murim");
  assert.ok(doc.getElementById("watchdog-dot").classList.contains("alive"));
  assert.match(doc.getElementById("hub-watchdog").textContent, /v5\.1\.0/);
  assert.match(doc.getElementById("hub-disk").textContent, /800\.5 GB/);

  // Usage & quotas rendered + refresh usage button works
  const usageHtml = doc.getElementById("usage-strip").innerHTML;
  assert.match(usageHtml, /OpenAI Codex/);
  assert.match(usageHtml, /RTX 5080/);
  const refreshUsageBtn = doc.getElementById("btn-refresh-usage");
  assert.ok(refreshUsageBtn, "Expected dynamically rendered #btn-refresh-usage");
  refreshUsageBtn.click();
  await flush();
  assert.ok(apiCalls.some((c) => c.url.includes("/api/usage") && c.url.includes("refresh=1")));

  // PR launch bar rendered
  assert.match(doc.getElementById("pr-launch-bar").innerHTML, /PR #19/);

  // 3D Office mounted & synced
  assert.equal(office3dCalls.created, 1);
  assert.ok(office3dCalls.updates >= 1);

  // Top-right Auto-Start PRs toggle was removed (moved onto per-stage PM/SA/Orchestrator cards)
  assert.equal(doc.getElementById("auto-start-prs"), null);
});

test("3D Studio HUD, Logs Rail, Glass HUD Tabs, and Model Selector sync (incl. Independent Cold Review)", async () => {
  const { doc, apiCalls, office3dCalls, flush } = createMockRuntime();
  await flush();

  // Reset View & Hide/Show HUD controls
  doc.getElementById("btn-office3d-reset").click();
  assert.equal(office3dCalls.resetCamera, 1);

  doc.getElementById("btn-office3d-expand").click();
  assert.ok(doc.getElementById("glass-hud").classList.contains("hidden"));
  doc.getElementById("btn-office3d-expand").click();
  assert.ok(!doc.getElementById("glass-hud").classList.contains("hidden"));

  // Logs rail tabs: ACTIVITY -> TECHNICAL
  const techTab = doc.querySelector('.deleg-rail-tab[data-rail="technical"]');
  techTab.click();
  assert.match(doc.getElementById("deleg-rail-list").innerHTML, /WATCHDOG #12/);
  assert.match(doc.getElementById("deleg-rail-list").innerHTML, /Sample alert line/);

  // Glass HUD tabs: Active -> All Stages -> Gates -> Models
  for (const tabName of ["all", "gates", "models"]) {
    doc.querySelector(`.glass-hud-tab[data-hud-tab="${tabName}"]`).click();
  }

  // Models tab must render SOFTWARE-ARCHITECT and nested Independent Cold Review subpanel
  const hudBody = doc.getElementById("glass-hud-body");
  const coldPanel = hudBody.querySelector('.cold-review-subpanel[data-stage-sub="ARCHITECT-COLD-REVIEW"]');
  assert.ok(coldPanel, "Expected nested Independent Cold Review subpanel in Models tab");

  // Default for architect-cold-review must be antigravity / gemini-4-neon / high
  const crProv = coldPanel.querySelector(".pr-sel-provider");
  const crMod = coldPanel.querySelector(".pr-sel-model");
  const crThink = coldPanel.querySelector(".pr-sel-thinking");
  assert.equal(crProv.value, "antigravity");
  assert.equal(crMod.value, "gemini-4-neon");
  assert.equal(crThink.value, "high");

  // Switch provider to openai-codex and fire change: sibling Model dropdown MUST update & persist without snapping back!
  crProv.value = "openai-codex";
  crProv.dispatchEvent({ type: "change" });
  await flush();

  const ovPost = apiCalls.find((c) => c.url === "/api/pipeline/overrides" && c.body?.role === "architect-cold-review");
  assert.ok(ovPost, "Expected POST /api/pipeline/overrides for architect-cold-review");
  assert.deepEqual(
    { provider: ovPost.body.provider, model: ovPost.body.model, thinking: ovPost.body.thinking },
    { provider: "openai-codex", model: "gpt-6.3-astra", thinking: "high" }
  );

  // Re-query after re-render and verify sibling model options & badge updated
  const updatedPanel = hudBody.querySelector('.cold-review-subpanel[data-stage-sub="ARCHITECT-COLD-REVIEW"]');
  assert.equal(updatedPanel.querySelector(".pr-sel-provider").value, "openai-codex");
  assert.equal(updatedPanel.querySelector(".pr-sel-model").value, "gpt-6.3-astra");
  assert.match(updatedPanel.innerHTML, /Custom/);
  assert.equal(
    updatedPanel.querySelectorAll(".btn-stage").length,
    0,
    "Expected zero Start/Stop/Resume buttons on ARCHITECT-COLD-REVIEW subpanel"
  );

  // Clicking Start on parent SOFTWARE-ARCHITECT in Models tab triggers POST /api/stage/action for SOFTWARE-ARCHITECT
  hudBody.querySelector('.btn-stage-start[data-stage-id="SOFTWARE-ARCHITECT"]').click();
  await flush();
  const stagePost = apiCalls.find((c) => c.url === "/api/stage/action" && c.body?.stage_id === "SOFTWARE-ARCHITECT");
  assert.ok(stagePost, "Expected POST /api/stage/action for SOFTWARE-ARCHITECT");
  assert.equal(stagePost.body.action, "start");
  assert.equal(stagePost.body.role, "software-architect");
});

test("Inspector warns on partial context packets and offers the original download", async () => {
  const { doc, flush } = createMockRuntime({}, ({ url }) => {
    if (url.startsWith("/api/brief")) return { ok: true, json: async () => ({ content: "Preview", truncated: true }) };
  });
  await flush();
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]').click();
  await flush();
  const body = doc.getElementById("insp-body");
  body.querySelector('.insp-subtab[data-doc="brief"]').click();
  await flush();
  assert.match(doc.getElementById("insp-log-box").textContent, /Partial context packet.*\n\nPreview/);
  assert.match(body.innerHTML, /SOFTWARE-ARCHITECT.md.*download=1/);
});

test("Inspector distinguishes superseded, unknown, live and reset runs; HUD reports non-token exits", async () => {
  const node = { kind: "ticket", title: "Dispatch", owner: "Implementer", group_index: 1, group_name: "Group 1",
    depends_on: [], checks: [], git: { exists: false } };
  const { doc, flush } = createMockRuntime({
    groups: [{ index: 1, name: "Group 1" }], edges: [],
    reset_history: [{ ticket_id: "REM0-OLD", run_id: "old", reset_utc: "12:34" }],
    nodes: [
      { ...node, id: "ARCH-006", status: "merged", merged_with_warning: true,
        runs: [{ run_id: "merged", exit_code: -15, rel_path: "merged.log" }] },
      { ...node, id: "REM0-SYNC", status: "running", parent_id: "REM0-OLD", downstream_owner: "ARCH-006",
        runs: [{ run_id: "older", exit_code: null, attempt: 2, rel_path: "older.log" },
               { run_id: "current", exit_code: null, attempt: 2, is_live: true, rel_path: "current.log" }] },
      { ...node, id: "ARCH-007", status: "failed", runs: [{ run_id: "gone", exit_code: null, rel_path: "gone.log" }] },
    ],
  });
  await flush();
  const hud = doc.getElementById("glass-hud-body").innerHTML;
  assert.match(hud, /EXIT -15/);
  assert.doesNotMatch(hud, /TRUNCATED/);
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");
  dag.querySelector('.node-card[data-id="REM0-SYNC"]').click();
  await flush();
  const body = doc.getElementById("insp-body");
  assert.match(body.innerHTML, /REM0-OLD \(reset 12:34\)/);
  assert.match(body.innerHTML, /Downstream owner:/);
  assert.match(body.querySelector('[data-log="older.log"]').innerHTML, /SUPERSEDED/);
  assert.match(body.querySelector('[data-log="current.log"]').innerHTML, /● LIVE/);
  body.querySelector('[data-related="ARCH-006"]').click();
  assert.match(doc.getElementById("insp-id").innerHTML, /ARCH-006/);
  dag.querySelector('.node-card[data-id="ARCH-007"]').click();
  await flush();
  assert.match(body.innerHTML, /UNKNOWN/);
  assert.doesNotMatch(body.innerHTML, /● LIVE/);
});

test("Classic DAG view, Inspector Breakdown (Logs/Brief/Cold Review), and Bottom Drawer tabs", async () => {
  const { doc, flush } = createMockRuntime();
  await flush();

  // Switch to Classic DAG
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  assert.equal(doc.getElementById("delegation-view").style.display, "none");
  assert.ok(doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]'));
  assert.ok(
    doc.getElementById("dag-columns").querySelector('.cold-review-subpanel[data-stage-sub="ARCHITECT-COLD-REVIEW"]'),
    "Expected Independent Cold Review controls inside DAG SOFTWARE-ARCHITECT card"
  );
  assert.match(doc.getElementById("dag-edges").innerHTML, /<path /);

  // Click SOFTWARE-ARCHITECT node card -> opens Inspector with Architect Breakdown & Cold Review controls
  doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]').click();
  await flush();
  const insp = doc.getElementById("inspector");
  assert.ok(!insp.classList.contains("collapsed"));
  assert.match(doc.getElementById("insp-body").innerHTML, /Architect Verification Breakdown/);
  assert.match(doc.getElementById("insp-body").innerHTML, /Requirements &amp; Architecture/);
  assert.ok(doc.getElementById("insp-body").querySelector('.cold-review-subpanel[data-stage-sub="ARCHITECT-COLD-REVIEW"]'));
  assert.match(doc.getElementById("insp-log-box").textContent, /COLD-REVIEW: pass=1 status=PASS/);

  // Switch Inspector doc subtab to Context Packet
  doc.getElementById("insp-body").querySelector('.insp-subtab[data-doc="brief"]').click();
  await flush();
  assert.match(doc.getElementById("insp-log-box").textContent, /Context Packet for SOFTWARE-ARCHITECT/);

  // Close Inspector
  doc.getElementById("btn-close-inspector").click();
  assert.ok(insp.classList.contains("collapsed"));

  // Bottom drawer tabs & collapse toggle
  doc.querySelector('.tab-btn[data-tab="watchdog"]').click();
  assert.ok(doc.getElementById("tab-watchdog").classList.contains("active"));
  doc.querySelector('.tab-btn[data-tab="processes"]').click();
  assert.ok(doc.getElementById("tab-processes").classList.contains("active"));
  assert.match(doc.getElementById("tab-processes").innerHTML, /pi-profile orchestrator/);
  const tabsBody = doc.getElementById("tabs-body");
  const wasCollapsed = tabsBody.classList.contains("collapsed");
  doc.getElementById("btn-toggle-bottom").click();
  assert.equal(tabsBody.classList.contains("collapsed"), !wasCollapsed);
});

test("PM Chat drawer routing from 3D office, chat send/reset, and image lightbox", async () => {
  const { doc, windowObj, apiCalls, office3dCalls, flush } = createMockRuntime();
  await flush();

  // Clicking Product Manager agent in 3D office opens the PM Chat drawer
  office3dCalls.onSelectAgent(null, "product-manager");
  await flush();

  const drawer = doc.getElementById("pm-chat-drawer");
  assert.ok(!drawer.classList.contains("collapsed"), "Expected PM Chat drawer to open");
  assert.match(doc.getElementById("pm-chat-messages").innerHTML, /option-a\.png/);

  // Clicking inline image card opens lightbox; Escape closes it
  const imgCard = doc.getElementById("pm-chat-messages").querySelector(".pm-img-card");
  assert.ok(imgCard, "Expected inline look-lock image card in PM Chat");
  imgCard.click();
  assert.equal(doc.getElementById("img-lightbox").style.display, "flex");
  windowObj.dispatchEvent({ type: "keydown", key: "Escape" });
  assert.equal(doc.getElementById("img-lightbox").style.display, "none");

  // Send a message in PM Chat
  const input = doc.getElementById("pm-chat-input");
  input.value = "Draft v0.3.0 spec";
  doc.getElementById("btn-pm-send").click();
  await flush();
  const sendCall = apiCalls.find((c) => c.url === "/api/pm-chat/send" && c.method === "POST");
  assert.ok(sendCall, "Expected POST /api/pm-chat/send");
  assert.equal(sendCall.body.message, "Draft v0.3.0 spec");

  // Reset chat in PM Chat
  doc.getElementById("btn-pm-reset").click();
  await flush();
  assert.ok(apiCalls.some((c) => c.url === "/api/pm-chat/reset" && c.method === "POST"));

  // Close drawer
  doc.getElementById("btn-pm-close").click();
  assert.ok(drawer.classList.contains("collapsed"));
});

test("Mobile navigation bar and collapsible hub summary toggle", async () => {
  const { doc, windowObj, flush } = createMockRuntime();
  windowObj.innerWidth = 420;
  await flush();

  // Toggle mobile hub drawer
  const hubToggle = doc.getElementById("btn-mobile-hub-toggle");
  const hubStrip = doc.getElementById("hub-strip");
  assert.ok(!hubStrip.classList.contains("mobile-open"));
  hubToggle.click();
  assert.ok(hubStrip.classList.contains("mobile-open"));

  // Mobile nav switching across pipeline -> pm-chat -> watchdog -> processes -> pipeline
  const shell = doc.querySelector(".app-shell");
  const drawer = doc.getElementById("pm-chat-drawer");
  doc.querySelector('.mobile-nav-btn[data-view="pm-chat"]').click();
  await flush();
  assert.equal(shell.dataset.mobileView, "pm-chat");
  assert.ok(!drawer.classList.contains("collapsed"));

  doc.querySelector('.mobile-nav-btn[data-view="watchdog"]').click();
  assert.ok(drawer.classList.contains("collapsed"));
  assert.ok(doc.getElementById("tab-watchdog").classList.contains("active"));

  doc.querySelector('.mobile-nav-btn[data-view="processes"]').click();
  assert.ok(doc.getElementById("tab-processes").classList.contains("active"));

  doc.querySelector('.mobile-nav-btn[data-view="pipeline"]').click();
  assert.equal(shell.dataset.mobileView, "pipeline");
});

test("3D office navigation: every POI/desk seat is clear and all 552 A* routes avoid every furniture obstacle", () => {
  const obstacles = buildStudioObstacles();
  const nav = new StudioNavigator(obstacles);

  // Compute all 9 desk seat positions exactly as office3d.js does (seatLocal z = +0.78 rotated by rotY)
  const deskSeats = DESK_SLOTS.map((slot, idx) => ({
    label: `desk-seat-${idx}`,
    x: slot.x + Math.sin(slot.rotY) * 0.78,
    z: slot.z + Math.cos(slot.rotY) * 0.78,
  }));
  const allPoints = [
    ...STUDIO_POI_SPECS.map((p, i) => ({ label: `poi-${i}-${p.action}`, x: p.x, z: p.z })),
    ...deskSeats,
  ];

  // 1. Every single POI and desk seat must be strictly outside all furniture + agent radius
  for (const pt of allPoints) {
    assert.ok(
      isPointClear(pt.x, pt.z, obstacles, AGENT_RADIUS),
      `${pt.label} (${pt.x.toFixed(2)}, ${pt.z.toFixed(2)}) overlaps an obstacle or wall`
    );
  }

  // 2. All-pairs A* pathing check (24 x 23 = 552 routes): zero obstacle penetrations on any segment
  for (let i = 0; i < allPoints.length; i++) {
    for (let j = 0; j < allPoints.length; j++) {
      if (i === j) continue;
      const a = allPoints[i];
      const b = allPoints[j];
      const waypoints = nav.findPath(a.x, a.z, b.x, b.z);
      assert.ok(waypoints.length >= 1, `No path from ${a.label} to ${b.label}`);
      const last = waypoints[waypoints.length - 1];
      assert.ok(
        Math.hypot(last.x - b.x, last.z - b.z) < 0.05,
        `Path from ${a.label} to ${b.label} did not end at target`
      );
      let prev = { x: a.x, z: a.z };
      for (const wp of waypoints) {
        assert.ok(
          isSegmentClear(prev.x, prev.z, wp.x, wp.z, obstacles, AGENT_RADIUS - 0.02, 0.1),
          `Segment (${prev.x.toFixed(2)},${prev.z.toFixed(2)})->(${wp.x.toFixed(2)},${wp.z.toFixed(2)}) on route ${a.label}->${b.label} clips an obstacle`
        );
        prev = wp;
      }
    }
  }

  // 3. Multi-agent dynamic avoidance simulation: head-on agents sidestep and never penetrate furniture
  const aPos = { x: -3.5, z: -0.55 };
  const bPos = { x: 2.5, z: -0.55 };
  const aPath = nav.findPath(aPos.x, aPos.z, 2.5, -0.55);
  const bPath = nav.findPath(bPos.x, bPos.z, -3.5, -0.55);
  let minPeerDist = Infinity;
  for (let step = 0; step < 300; step++) {
    const rA = nav.stepAgent(aPos, aPath, [bPos], 2.0, 0.04);
    const rB = nav.stepAgent(bPos, bPath, [aPos], 2.0, 0.04);
    aPos.x = rA.x;
    aPos.z = rA.z;
    bPos.x = rB.x;
    bPos.z = rB.z;
    assert.ok(isPointClear(aPos.x, aPos.z, obstacles, AGENT_RADIUS - 0.01), "Agent A penetrated obstacle");
    assert.ok(isPointClear(bPos.x, bPos.z, obstacles, AGENT_RADIUS - 0.01), "Agent B penetrated obstacle");
    minPeerDist = Math.min(minPeerDist, Math.hypot(aPos.x - bPos.x, aPos.z - bPos.z));
    if (rA.arrived && rB.arrived) break;
  }
  assert.ok(minPeerDist > AGENT_RADIUS * 1.3, `Agents walked too close / overlapped (minDist=${minPeerDist.toFixed(3)})`);
  assert.ok(Math.hypot(aPos.x - 2.5, aPos.z + 0.55) < 0.2, "Agent A failed to reach goal");
  assert.ok(Math.hypot(bPos.x + 3.5, bPos.z + 0.55) < 0.2, "Agent B failed to reach goal");

  // 4. Hard collision recovery: points starting deep inside a desk, collab table, or wall get pushed out cleanly
  for (const badPt of [
    { x: 0.0, z: -2.8 },   // center of Orchestrator desk
    { x: 6.55, z: 1.85 },  // center of round collaboration table
    { x: 6.55, z: 4.18 },  // center of lounge sofa
    { x: -9.5, z: 0.0 },   // outside left wall
  ]) {
    const fixed = resolveStaticCollisions(badPt, obstacles, AGENT_RADIUS);
    assert.ok(
      isPointClear(fixed.x, fixed.z, obstacles, AGENT_RADIUS - 0.005),
      `resolveStaticCollisions failed to clear (${badPt.x}, ${badPt.z}) -> (${fixed.x.toFixed(2)}, ${fixed.z.toFixed(2)})`
    );
  }
});

test("Product Manager independent cold review keeps model picker without Start/Stop/Resume buttons", async () => {
  const { doc, apiCalls, flush } = createMockRuntime();
  await flush();

  // Switch to Classic DAG and inspect PRODUCT-MANAGER card
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const pmCard = doc.getElementById("dag-columns").querySelector('.node-card[data-id="PRODUCT-MANAGER"]');
  assert.ok(pmCard, "Expected PRODUCT-MANAGER card in DAG view");

  // PRODUCT-MANAGER itself still has Start/Stop/Resume buttons
  const pmStartBtn = pmCard.querySelector('.btn-stage-start[data-stage-id="PRODUCT-MANAGER"]');
  assert.ok(pmStartBtn, "Expected Start button on PRODUCT-MANAGER card");

  // PM-COLD-REVIEW subpanel renders its model picker, but NO Start/Stop/Resume buttons
  const pmColdPanel = pmCard.querySelector('.cold-review-subpanel[data-stage-sub="PM-COLD-REVIEW"]');
  assert.ok(pmColdPanel, "Expected PM-COLD-REVIEW subpanel inside PRODUCT-MANAGER card");
  assert.ok(pmColdPanel.querySelector('.node-model-picker[data-role="pm-cold-review"]'), "Expected pm-cold-review model picker");
  assert.equal(
    pmColdPanel.querySelectorAll(".btn-stage").length,
    0,
    "Expected zero Start/Stop/Resume buttons on PM-COLD-REVIEW subpanel"
  );

  // Also verify Inspector panel for PRODUCT-MANAGER omits Start/Stop/Resume on PM-COLD-REVIEW
  pmCard.click();
  await flush();
  const inspPmCold = doc.getElementById("insp-body").querySelector('.cold-review-subpanel[data-stage-sub="PM-COLD-REVIEW"]');
  assert.ok(inspPmCold, "Expected PM-COLD-REVIEW subpanel inside PRODUCT-MANAGER inspector");
  assert.equal(inspPmCold.querySelectorAll(".btn-stage").length, 0);

  // Also verify DAG & Inspector SOFTWARE-ARCHITECT cold-review subpanel omits Start/Stop/Resume buttons
  const archCard = doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]');
  const archColdPanel = archCard.querySelector('.cold-review-subpanel[data-stage-sub="ARCHITECT-COLD-REVIEW"]');
  assert.ok(archColdPanel, "Expected ARCHITECT-COLD-REVIEW subpanel inside SOFTWARE-ARCHITECT card");
  assert.ok(archColdPanel.querySelector('.node-model-picker[data-role="architect-cold-review"]'));
  assert.equal(archColdPanel.querySelectorAll(".btn-stage").length, 0);

  // Clicking PRODUCT-MANAGER Start triggers POST /api/stage/action for PRODUCT-MANAGER
  pmStartBtn.click();
  await flush();
  const pmStartPost = apiCalls.find((c) => c.url === "/api/stage/action" && c.body?.stage_id === "PRODUCT-MANAGER");
  assert.ok(pmStartPost, "Expected POST /api/stage/action for PRODUCT-MANAGER");
  assert.equal(pmStartPost.body.action, "start");
  assert.equal(pmStartPost.body.role, "product-manager");
});

test("Default Models drawer opens, updates provider/model options, persists defaults, and resets cleanly", async () => {
  const { doc, apiCalls, flush } = createMockRuntime();
  await flush();

  const drawer = doc.getElementById("defaults-drawer");
  assert.ok(drawer.classList.contains("collapsed"), "Default Models drawer should start collapsed");

  // Open drawer from topbar button
  doc.getElementById("btn-default-models").click();
  await flush();
  assert.ok(!drawer.classList.contains("collapsed"), "Default Models drawer should open on button click");

  const body = doc.getElementById("defaults-drawer-body");
  assert.equal(body.querySelectorAll(".defaults-role-row").length, 11, "Expected 11 active LLM roles in Default Models drawer (including Orchestrator bounded escalation, excluding retired overseer)");
  const orchRow = body.querySelector('.defaults-role-row[data-default-role="orchestrator"]');
  assert.ok(orchRow, "Orchestrator (Bounded Escalation) must appear in Default Models drawer");
  assert.match(orchRow.innerHTML, /Orchestrator \(Bounded Escalation\)/);
  assert.equal(body.querySelector('.defaults-role-row[data-default-role="overseer"]'), null, "Retired overseer must not appear in Default Models drawer");
  assert.equal(body.querySelector('.defaults-role-row[data-default-role="overseer-remediator"]'), null, "Retired overseer-remediator must not appear in Default Models drawer");

  // Switch pm-cold-review default provider to openai-codex and verify model select updates
  const pmColdRow = body.querySelector('.defaults-role-row[data-default-role="pm-cold-review"]');
  assert.ok(pmColdRow);
  const provSel = pmColdRow.querySelector(".def-sel-provider");
  provSel.value = "openai-codex";
  provSel.dispatchEvent({ type: "change" });
  await flush();

  const updatedRow = body.querySelector('.defaults-role-row[data-default-role="pm-cold-review"]');
  assert.equal(updatedRow.querySelector(".def-sel-provider").value, "openai-codex");
  assert.equal(updatedRow.querySelector(".def-sel-model").value, "gpt-6.3-astra");

  // Save Defaults -> POST /api/defaults/models
  doc.getElementById("btn-defaults-save").click();
  await flush();
  const saveCall = apiCalls.find((c) => c.url === "/api/defaults/models" && c.method === "POST" && !c.body?.reset);
  assert.ok(saveCall, "Expected POST /api/defaults/models on Save Defaults");
  assert.deepEqual(saveCall.body.roles["pm-cold-review"], {
    provider: "openai-codex",
    model: "gpt-6.3-astra",
    thinking: "high",
  });
  assert.match(doc.getElementById("defaults-status").textContent, /Saved!/);
  assert.match(body.querySelector('.defaults-role-row[data-default-role="pm-cold-review"]').innerHTML, /Saved Default/);

  // Reset to Built-in -> POST /api/defaults/models with reset=true
  doc.getElementById("btn-defaults-reset").click();
  await flush();
  const resetCall = apiCalls.find((c) => c.url === "/api/defaults/models" && c.method === "POST" && c.body?.reset === true);
  assert.ok(resetCall, "Expected POST /api/defaults/models with reset=true");
  assert.match(doc.getElementById("defaults-status").textContent, /Reverted to built-in/);

  // Close drawer
  doc.getElementById("btn-defaults-close").click();
  assert.ok(drawer.classList.contains("collapsed"));
});

test("Primary stages (PM, Software Architect, Orchestrator) render Auto-start toggles and call /api/automation", async () => {
  const { doc, apiCalls, flush } = createMockRuntime();
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");

  // All three primary stages have an Auto-start toggle; ticket node ARCH-001 does not
  for (const sid of ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR"]) {
    const card = dag.querySelector(`.node-card[data-id="${sid}"]`);
    assert.ok(card, `Expected DAG card for ${sid}`);
    assert.ok(card.querySelector(`.stage-auto-start-input[data-stage-id="${sid}"]`), `Expected Auto-start toggle on ${sid}`);
  }
  const ticketCard = dag.querySelector('.node-card[data-id="ARCH-001"]');
  assert.ok(ticketCard);
  assert.equal(ticketCard.querySelectorAll(".stage-auto-start-input").length, 0, "Ticket cards must not have Auto-start toggles");

  // Toggle SOFTWARE-ARCHITECT Auto-start ON
  const saInput = dag.querySelector('.stage-auto-start-input[data-stage-id="SOFTWARE-ARCHITECT"]');
  saInput.checked = true;
  saInput.dispatchEvent({ type: "change" });
  await flush();
  const saCall = apiCalls.find((c) => c.url === "/api/automation" && c.body?.stage === "SOFTWARE-ARCHITECT");
  assert.ok(saCall && saCall.body.enabled === true, "Expected POST /api/automation for SOFTWARE-ARCHITECT");
  assert.ok(
    dag.querySelector('.stage-auto-start-row[data-auto-stage="SOFTWARE-ARCHITECT"]').classList.contains("armed"),
    "SOFTWARE-ARCHITECT Auto-start row should show armed state"
  );

  // Toggle ORCHESTRATOR Auto-start ON
  const orchInput = dag.querySelector('.stage-auto-start-input[data-stage-id="ORCHESTRATOR"]');
  orchInput.checked = true;
  orchInput.dispatchEvent({ type: "change" });
  await flush();
  const orchCall = apiCalls.find((c) => c.url === "/api/automation" && c.body?.stage === "ORCHESTRATOR");
  assert.ok(orchCall && orchCall.body.enabled === true, "Expected POST /api/automation for ORCHESTRATOR");

  // Toggle PRODUCT-MANAGER Auto-start ON
  const pmInput = dag.querySelector('.stage-auto-start-input[data-stage-id="PRODUCT-MANAGER"]');
  pmInput.checked = true;
  pmInput.dispatchEvent({ type: "change" });
  await flush();
  const pmCall = apiCalls.find((c) => c.url === "/api/automation" && c.body?.stage === "PRODUCT-MANAGER");
  assert.ok(pmCall && pmCall.body.enabled === true, "Expected POST /api/automation for PRODUCT-MANAGER");
  assert.ok(
    dag.querySelector('.stage-auto-start-row[data-auto-stage="PRODUCT-MANAGER"]').classList.contains("armed"),
    "PRODUCT-MANAGER Auto-start row should show armed state"
  );
});

test("Shared Files drawer opens, filters files, opens image lightbox, copies direct link, and deletes", async () => {
  const { doc, apiCalls, flush } = createMockRuntime();
  await flush();

  const drawer = doc.getElementById("files-drawer");
  assert.ok(drawer.classList.contains("collapsed"), "Files drawer should start collapsed");

  // Open Files drawer from topbar
  doc.getElementById("btn-shared-files").click();
  await flush();
  assert.ok(!drawer.classList.contains("collapsed"), "Files drawer should open on click");
  assert.equal(doc.getElementById("files-dir-code").textContent, "/home/andylam/agent-files");

  const body = doc.getElementById("files-drawer-body");
  assert.equal(body.querySelectorAll(".shared-img-card").length, 2);
  assert.ok(body.querySelector(".shared-file-tile"), "Non-image PDF should render file preview tile");

  // Filter by filename / extension
  const search = doc.getElementById("files-search-input");
  search.value = "pdf";
  search.dispatchEvent({ type: "input" });
  assert.equal(body.querySelectorAll(".shared-img-card").length, 1);
  search.value = "";
  search.dispatchEvent({ type: "input" });
  assert.equal(body.querySelectorAll(".shared-img-card").length, 2);

  // Clicking image thumbnail opens lightbox with direct /files/ URL
  body.querySelector(".shared-img-thumb-wrap").click();
  assert.equal(doc.getElementById("img-lightbox").style.display, "flex");
  assert.equal(doc.getElementById("lightbox-img").src, "/files/v0.2.1/harbor-concept.png");

  // Clicking Copy Link updates status with direct link
  body.querySelector(".btn-file-copy-link").click();
  await flush();
  assert.match(doc.getElementById("files-status").textContent, /\/files\/v0\.2\.1\/harbor-concept\.png/);

  // Clicking Delete calls POST /api/files/delete and removes the card
  body.querySelector('.btn-file-delete[data-rel-path="look-lock.pdf"]').click();
  await flush();
  const delCall = apiCalls.find((c) => c.url === "/api/files/delete" && c.method === "POST");
  assert.ok(delCall && delCall.body.rel_path === "look-lock.pdf");
  assert.equal(body.querySelectorAll(".shared-img-card").length, 1);

  // Uploading via file picker with optional subfolder posts to /api/files/upload and renders new card
  const folderInput = doc.getElementById("files-folder-input");
  folderInput.value = "refs/v2";
  const uploadInput = doc.getElementById("files-upload-input");
  uploadInput.files = [{ name: "concept.png", size: 2048, type: "image/png" }];
  uploadInput.dispatchEvent({ type: "change" });
  await flush();
  const upCall = apiCalls.find((c) => c.url.startsWith("/api/files/upload?") && c.method === "POST");
  assert.ok(upCall, "Expected POST /api/files/upload call");
  assert.match(upCall.url, /name=concept\.png/);
  assert.match(upCall.url, /folder=refs%2Fv2/);
  assert.equal(body.querySelectorAll(".shared-img-card").length, 2);
  assert.match(doc.getElementById("files-status").textContent, /Uploaded refs\/v2\/concept\.png/);

  // Drag-and-drop onto dropzone uploads files as well
  folderInput.value = "";
  const dropzone = doc.getElementById("files-upload-dropzone");
  dropzone.dispatchEvent({
    type: "drop",
    preventDefault() {},
    dataTransfer: { files: [{ name: "spec-notes.txt", size: 64, type: "text/plain" }] },
  });
  await flush();
  assert.equal(body.querySelectorAll(".shared-img-card").length, 3);
  assert.match(doc.getElementById("files-status").textContent, /Uploaded spec-notes\.txt/);

  // Close drawer
  doc.getElementById("btn-files-close").click();
  assert.ok(drawer.classList.contains("collapsed"));
});

test("All stages render a Reset button that posts action=reset to /api/stage/action", async () => {
  const { doc, apiCalls, flush } = createMockRuntime();
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");
  for (const sid of ["PRODUCT-MANAGER", "SOFTWARE-ARCHITECT", "ORCHESTRATOR", "ARCH-001"]) {
    const resetBtn = dag.querySelector(`.btn-stage-reset[data-stage-id="${sid}"]`);
    assert.ok(resetBtn, `Expected Reset button on ${sid}`);
    assert.equal(resetBtn.dataset.action, "reset");
  }

  // Click Reset on ARCH-001 -> posts /api/stage/action with action="reset"
  dag.querySelector('.btn-stage-reset[data-stage-id="ARCH-001"]').click();
  await flush();
  const resetPost = apiCalls.find((c) => c.url === "/api/stage/action" && c.body?.stage_id === "ARCH-001" && c.body?.action === "reset");
  assert.ok(resetPost, "Expected POST /api/stage/action with action=reset for ARCH-001");
});

test("Classic DAG bundles bipartite barriers into a Sync Bus, adds arrowheads, and highlights upstream/downstream on hover", async () => {
  const mkNode = (id, col, grp, deps = [], parallel = false) => ({
    id,
    kind: "ticket",
    title: id,
    owner: "Implementer",
    role_key: "implementer",
    group_index: col,
    group_name: grp,
    parallel,
    status: "pending",
    depends_on: deps,
    runs: [],
    git: { exists: false, dirty_count: 0, commits: [] },
  });

  const nodes = [
    mkNode("ARCH-001", 1, "Group 1", [], false),
    mkNode("ARCH-002", 2, "Group 2", ["ARCH-001"], true),
    mkNode("ARCH-003", 2, "Group 2", ["ARCH-001"], true),
    mkNode("ARCH-005", 3, "Group 3", ["ARCH-002", "ARCH-003"], true),
    mkNode("ARCH-006", 3, "Group 3", ["ARCH-002", "ARCH-003"], true),
    mkNode("ARCH-008", 4, "Group 4", ["ARCH-005", "ARCH-006"], false),
  ];
  const edges = [
    { from: "ARCH-001", to: "ARCH-002", active: false, done: true },
    { from: "ARCH-001", to: "ARCH-003", active: false, done: true },
    { from: "ARCH-002", to: "ARCH-005", active: true, done: false },
    { from: "ARCH-002", to: "ARCH-006", active: true, done: false },
    { from: "ARCH-003", to: "ARCH-005", active: true, done: false },
    { from: "ARCH-003", to: "ARCH-006", active: true, done: false },
    { from: "ARCH-005", to: "ARCH-008", active: false, done: false },
    { from: "ARCH-006", to: "ARCH-008", active: false, done: false },
  ];

  const { doc, flush } = createMockRuntime({ nodes, edges });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const svgHtml = doc.getElementById("dag-edges").innerHTML;

  // Arrowhead markers + complete bipartite Sync Bus spine & junction dots
  assert.match(svgHtml, /id="dag-arrow-default"/);
  assert.match(svgHtml, /id="dag-arrow-up"/);
  assert.match(svgHtml, /id="dag-arrow-down"/);
  assert.match(svgHtml, /data-bus="spine"/);
  assert.match(svgHtml, /class="dag-bus-dot /);
  assert.match(svgHtml, /marker-end="url\(#dag-arrow-/);

  // Hover ARCH-002 -> upstream ARCH-001 highlighted cyan (focus-up), downstream ARCH-005/006 amber (focus-down), ARCH-008 dimmed
  const dag = doc.getElementById("dag-columns");
  const card2 = dag.querySelector('.node-card[data-id="ARCH-002"]');
  card2.dispatchEvent({ type: "mouseenter" });

  const hoverSvg = doc.getElementById("dag-edges").innerHTML;
  assert.match(hoverSvg, /focus-up/);
  assert.match(hoverSvg, /focus-down/);
  assert.match(hoverSvg, /data-bus="spine-focus"/);
  assert.ok(dag.querySelector('.node-card[data-id="ARCH-001"]').classList.contains("edge-upstream"));
  assert.ok(dag.querySelector('.node-card[data-id="ARCH-005"]').classList.contains("edge-downstream"));
  assert.ok(dag.querySelector('.node-card[data-id="ARCH-006"]').classList.contains("edge-downstream"));
  assert.ok(dag.querySelector('.node-card[data-id="ARCH-008"]').classList.contains("edge-dim"));

  // Mouseleave clears hover focus cleanly
  card2.dispatchEvent({ type: "mouseleave" });
  const clearedSvg = doc.getElementById("dag-edges").innerHTML;
  assert.doesNotMatch(clearedSvg, /focus-up/);
  assert.doesNotMatch(clearedSvg, /focus-down/);
  assert.ok(!dag.querySelector('.node-card[data-id="ARCH-008"]').classList.contains("edge-dim"));
});

test("Fresh monitor adheres to Default models and Reset clears stage and nested cold-review overrides", async () => {
  const { doc, flush } = createMockRuntime({
    role_defaults: {
      "product-manager": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      "pm-cold-review": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      "software-architect": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      "architect-cold-review": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      orchestrator: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      implementer: { provider: "antigravity", model: "gemini-4-hydrogen", thinking: "high" },
    },
    run_overrides: {
      version: "v0.2.0",
      roles: {
        "software-architect": { provider: "openai-codex", model: "stale-default-snapshot", thinking: "low" },
      },
      sources: {
        "software-architect": "default",
      },
    },
  });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");
  const archCard = dag.querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]');
  const archPicker = archCard.querySelector('.node-model-picker[data-role="software-architect"]');
  const crPicker = archCard.querySelector('.node-model-picker[data-role="architect-cold-review"]');

  // On fresh load, "default"-sourced snapshots are ignored and selectors adhere to Default
  assert.equal(archPicker.querySelector(".pr-sel-provider").value, "antigravity");
  assert.equal(archPicker.querySelector(".pr-sel-model").value, "gemini-4-neon");
  assert.match(archPicker.innerHTML, /Default/);
  assert.equal(crPicker.querySelector(".pr-sel-provider").value, "antigravity");
  assert.match(crPicker.innerHTML, /Default/);

  // Override both SOFTWARE-ARCHITECT and its nested ARCHITECT-COLD-REVIEW
  const archProv = archPicker.querySelector(".pr-sel-provider");
  archProv.value = "openai-codex";
  archProv.dispatchEvent({ type: "change" });
  await flush();

  const crProv = dag
    .querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"] .node-model-picker[data-role="architect-cold-review"] .pr-sel-provider');
  crProv.value = "openai-codex";
  crProv.dispatchEvent({ type: "change" });
  await flush();

  assert.equal(
    dag.querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"] .node-model-picker[data-role="software-architect"] .pr-sel-provider').value,
    "openai-codex"
  );
  assert.equal(
    dag.querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"] .node-model-picker[data-role="architect-cold-review"] .pr-sel-provider').value,
    "openai-codex"
  );

  // Clicking Reset on SOFTWARE-ARCHITECT resets BOTH the stage AND its overrides (incl. nested cold review) back to Default
  dag.querySelector('.btn-stage-reset[data-stage-id="SOFTWARE-ARCHITECT"]').click();
  await flush();

  const resetArchPicker = dag.querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"] .node-model-picker[data-role="software-architect"]');
  const resetCrPicker = dag.querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"] .node-model-picker[data-role="architect-cold-review"]');
  assert.equal(resetArchPicker.querySelector(".pr-sel-provider").value, "antigravity");
  assert.equal(resetArchPicker.querySelector(".pr-sel-model").value, "gemini-4-neon");
  assert.match(resetArchPicker.innerHTML, /Default/);
  assert.equal(resetCrPicker.querySelector(".pr-sel-provider").value, "antigravity");
  assert.equal(resetCrPicker.querySelector(".pr-sel-model").value, "gemini-4-neon");
  assert.match(resetCrPicker.innerHTML, /Default/);
});

test("Stage 1 Gates & Visual Review, Stage 2 Code Review, and Release Gate render Auto-start toggles", async () => {
  const mkStage = (id, col, grp, roleKey, owner) => ({
    id,
    kind: "milestone",
    title: id,
    owner,
    role_key: roleKey,
    group_index: col,
    group_name: grp,
    parallel: col === 5,
    status: "pending",
    depends_on: [],
    runs: [],
    git: { exists: false, dirty_count: 0, commits: [] },
  });

  const extraNodes = [
    mkStage("STAGE1-GATES", 5, "Stage 1: Gates & Visual Review", "orchestrator", "Orchestrator"),
    mkStage("REVIEW-DESIGN", 5, "Stage 1: Gates & Visual Review", "designer", "Designer"),
    mkStage("REVIEW-ART", 5, "Stage 1: Gates & Visual Review", "art-reviewer", "Art Reviewer"),
    mkStage("CODE-REVIEW", 6, "Stage 2: Code Review", "code-reviewer", "Code Reviewer"),
    mkStage("RELEASE-LOCK", 7, "Release Gate", "orchestrator", "Orchestrator"),
  ];

  const { doc, apiCalls, flush } = createMockRuntime({ nodes: extraNodes, edges: [] });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");

  for (const sid of ["STAGE1-GATES", "REVIEW-DESIGN", "REVIEW-ART", "CODE-REVIEW", "RELEASE-LOCK"]) {
    const input = dag.querySelector(`.stage-auto-start-input[data-stage-id="${sid}"]`);
    assert.ok(input, `Expected Auto-start toggle on ${sid}`);
    input.checked = true;
    input.dispatchEvent({ type: "change" });
    await flush();

    const call = apiCalls.find((c) => c.url === "/api/automation" && c.body?.stage === sid);
    assert.ok(call && call.body.enabled === true, `Expected POST /api/automation enabled=true for ${sid}`);
    assert.ok(
      dag.querySelector(`.stage-auto-start-row[data-auto-stage="${sid}"]`).classList.contains("armed"),
      `Expected ${sid} Auto-start row to show armed state`
    );
  }
});

test("Execution pipeline frontend guards: stale fetchState ignored, stageBusy prevents double-click, Auto-start error recovers, handoff banner formats stage name", async () => {
  let resolveSlowState = null;
  let resolveSlowAction = null;
  let failAutomation = false;

  const customInterceptor = async ({ url, method, body, baseState }) => {
    if (url.startsWith("/api/state") && url.includes("version=v0.1.0")) {
      // Simulate slow response for v0.1.0 that resolves AFTER user switches to v0.2.0
      return await new Promise((resolve) => {
        resolveSlowState = () =>
          resolve({
            ok: true,
            status: 200,
            json: async () => {
              const st = baseState();
              st.project = { ...st.project, version: "v0.1.0", versions: ["v0.2.0", "v0.1.0"] };
              return st;
            },
          });
      });
    }
    if (url.startsWith("/api/state") && url.includes("version=v0.2.0")) {
      const st = baseState();
      st.project = { ...st.project, version: "v0.2.0", versions: ["v0.2.0", "v0.1.0"] };
      return { ok: true, status: 200, json: async () => st };
    }
    if (url === "/api/stage/action" && method === "POST" && body.stage_id === "ARCH-001") {
      return await new Promise((resolve) => {
        resolveSlowAction = () =>
          resolve({
            ok: true,
            status: 200,
            json: async () => ({ ok: true, action: body.action, stage: body.stage_id, pid: 7777 }),
          });
      });
    }
    if (url === "/api/automation" && method === "POST" && failAutomation) {
      throw new Error("Simulated network failure");
    }
    return undefined;
  };

  const { doc, apiCalls, flush } = createMockRuntime(
    {
      automation: {
        enabled: false,
        stages: {
          "PRODUCT-MANAGER": false,
          "SOFTWARE-ARCHITECT": false,
          ORCHESTRATOR: false,
          "STAGE1-GATES": false,
          "REVIEW-DESIGN": false,
          "REVIEW-ART": false,
          "CODE-REVIEW": true,
          "RELEASE-LOCK": false,
        },
        last_event: {
          time_utc: "2026-12-13T19:00:00Z",
          project: "the-winds-of-murim",
          pr_number: null,
          version: "v0.2.0",
          stage: "CODE-REVIEW",
          started: true,
          pid: 9191,
          error: "",
        },
      },
    },
    customInterceptor
  );
  await flush();

  // 1. Auto-start handoff feedback must show stage name (never "PR #null")
  const prBar = doc.getElementById("pr-launch-bar");
  assert.match(prBar.innerHTML, /Auto-started CODE-REVIEW \(v0\.2\.0, PID 9191\)/);
  assert.doesNotMatch(prBar.innerHTML, /PR #null/);

  // 2. Out-of-order stale fetchState for v0.1.0 must NOT overwrite newer v0.2.0 state
  const verSel = doc.getElementById("version-select");
  verSel.innerHTML = `<option value="v0.2.0">v0.2.0</option><option value="v0.1.0">v0.1.0</option>`;
  verSel.value = "v0.1.0";
  verSel.dispatchEvent({ type: "change" });
  verSel.value = "v0.2.0";
  verSel.dispatchEvent({ type: "change" });
  await flush();
  assert.ok(resolveSlowState, "Expected slow v0.1.0 state fetch to be pending");
  resolveSlowState();
  await flush();
  assert.match(doc.getElementById("project-subtitle").textContent, /v0\.2\.0/);
  assert.doesNotMatch(doc.getElementById("project-subtitle").textContent, /v0\.1\.0/);

  // 3. Stage action busy guard disables buttons while in flight & suppresses duplicate clicks
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  const dag = doc.getElementById("dag-columns");
  const startBtn = dag.querySelector('.btn-stage-start[data-stage-id="ARCH-001"]');
  assert.ok(startBtn && !startBtn.disabled, "ARCH-001 Start should initially be enabled");
  startBtn.click();
  await flush();

  const busyStartBtn = dag.querySelector('.btn-stage-start[data-stage-id="ARCH-001"]');
  const busyResetBtn = dag.querySelector('.btn-stage-reset[data-stage-id="ARCH-001"]');
  assert.ok(busyStartBtn.disabled, "ARCH-001 Start button must be disabled while action is in flight");
  assert.ok(busyResetBtn.disabled, "ARCH-001 Reset button must be disabled while action is in flight");
  // Attempting a second click while busy must NOT send another POST
  busyStartBtn.click();
  await flush();
  const archCalls = apiCalls.filter((c) => c.url === "/api/stage/action" && c.body?.stage_id === "ARCH-001");
  assert.equal(archCalls.length, 1, "Duplicate click while stageBusy must not issue a second POST");
  resolveSlowAction();
  await flush();
  assert.ok(
    !dag.querySelector('.btn-stage-reset[data-stage-id="ARCH-001"]').disabled,
    "ARCH-001 buttons should re-enable after stage action settles"
  );

  // 4. Failed Auto-start toggle must re-enable and revert the checkbox cleanly
  failAutomation = true;
  const orchAutoInput = dag.querySelector('.stage-auto-start-input[data-stage-id="ORCHESTRATOR"]');
  assert.ok(orchAutoInput && !orchAutoInput.checked);
  orchAutoInput.checked = true;
  orchAutoInput.dispatchEvent({ type: "change" });
  await flush();
  const recoveredInput = dag.querySelector('.stage-auto-start-input[data-stage-id="ORCHESTRATOR"]');
  assert.ok(recoveredInput && !recoveredInput.disabled, "Auto-start checkbox must re-enable after network error");
  assert.equal(recoveredInput.checked, false, "Auto-start checkbox must revert to server state after network error");
});

test("Truncated output token limit warning badges and inspector banners render for merged-with-warning and failed nodes", async () => {
  const { doc, flush } = createMockRuntime({
    groups: [{ index: 1, name: "Group 3", parallel: true }],
    edges: [],
    nodes: [
      {
        id: "ARCH-012",
        kind: "ticket",
        title: "Working trades",
        owner: "Technical Artist",
        role_key: "technical-artist",
        model: "gpt-6.3-astra",
        thinking: "high",
        group_index: 1,
        group_name: "Group 3",
        status: "merged",
        merged_with_warning: true,
        output_truncated: true,
        exit_reason: "output_token_limit",
        merge_commit: { sha: "ec37a346", subject: "Merge v0.2.1-impl-ARCH-012 into v0.2.1-impl" },
        branch: "v0.2.1-impl-ARCH-012",
        depends_on: [],
        checks: [],
        owns: [],
        shared_edits: [],
        runs: [
          {
            run_id: "ARCH-012-1",
            dispatch_utc: "2026-12-13T21:36:41Z",
            duration_sec: 2232,
            exit_code: 1,
            output_truncated: true,
            exit_reason: "output_token_limit",
            rel_path: "v0.2.1/ARCH-012.log",
          },
        ],
        git: { exists: true, ahead_count: 1, dirty_count: 0, commits: [{ sha: "b064aeb2", subject: "ARCH-012: build trade meshes" }] },
      },
      {
        id: "ARCH-013",
        kind: "ticket",
        title: "Unmerged truncated task",
        owner: "Technical Artist",
        role_key: "technical-artist",
        model: "gpt-6.3-astra",
        thinking: "high",
        group_index: 1,
        group_name: "Group 3",
        status: "failed",
        merged_with_warning: false,
        output_truncated: true,
        exit_reason: "output_token_limit",
        merge_commit: null,
        branch: "v0.2.1-impl-ARCH-013",
        depends_on: [],
        checks: [],
        owns: [],
        shared_edits: [],
        runs: [
          {
            run_id: "ARCH-013-1",
            dispatch_utc: "2026-12-13T21:40:00Z",
            duration_sec: 900,
            exit_code: 1,
            output_truncated: true,
            exit_reason: "output_token_limit",
            rel_path: "v0.2.1/ARCH-013.log",
          },
        ],
        git: { exists: true, ahead_count: 1, dirty_count: 0, commits: [{ sha: "deadbeef", subject: "WIP: partial" }] },
      },
    ],
  });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();
  const dag = doc.getElementById("dag-columns");
  const arch12Card = dag.querySelector('.node-card[data-id="ARCH-012"]');
  const arch13Card = dag.querySelector('.node-card[data-id="ARCH-013"]');

  assert.ok(arch12Card && arch12Card.classList.contains("status-merged"), "ARCH-012 card must render as merged");
  assert.ok(arch12Card.querySelector(".badge-warn"), "ARCH-012 card must render warning badge");
  assert.match(arch12Card.innerHTML, /TRUNCATED/);
  assert.match(arch12Card.innerHTML, /⚠ CHECKS/);

  assert.ok(arch13Card && arch13Card.classList.contains("status-failed"), "ARCH-013 card must render as failed");
  assert.ok(arch13Card.querySelector(".badge-warn"), "ARCH-013 card must render truncated warning badge");
  assert.match(arch13Card.innerHTML, /token limit/);
  assert.match(arch13Card.innerHTML, /1 unmerged/);

  // Clicking ARCH-012 opens inspector with verified-merged warning banner + truncated run badge
  arch12Card.click();
  await flush();
  const inspBody = doc.getElementById("insp-body");
  assert.ok(inspBody.querySelector(".insp-warn-banner"), "ARCH-012 inspector must show verified-merged warning banner");
  assert.match(inspBody.innerHTML, /Verified Merged Despite Non-Zero Exit \(Output Token Limit\)/);
  assert.match(inspBody.innerHTML, /ec37a346/);
  assert.match(inspBody.innerHTML, /Check evidence missing or failed/);
  assert.match(inspBody.innerHTML, /Verification: unknown/);
  assert.doesNotMatch(inspBody.innerHTML, /No restart is required/);
  assert.match(inspBody.innerHTML, /✗ 1 • truncated/);

  // Clicking ARCH-013 opens inspector with unmerged token-limit danger banner
  arch13Card.click();
  await flush();
  assert.ok(inspBody.querySelector(".insp-warn-danger"), "ARCH-013 inspector must show unmerged danger banner");
  assert.match(inspBody.innerHTML, /Output Token Limit Reached \(Not Merged\)/);
  assert.match(inspBody.innerHTML, /1 unmerged commit/);
});

test("Git probe errors do not render clean or zero ahead in the DAG and inspector", async () => {
  const nodes = [null, 0, 2].map((count, index) => ({
    id: `ARCH-00${index + 1}`, kind: "ticket", title: "Test", owner: "Implementer",
    group_index: 1, group_name: "Group 1", status: "running", depends_on: [], runs: [],
    live: { elapsed_sec: 10 },
    git: { exists: true, dirty_count: count, dirty_known: count !== null, ahead_count: null,
      commits: [{ sha: "1234abcd", subject: "test" }] },
  }));
  const { doc, flush } = createMockRuntime({ nodes, edges: [] });
  await flush();
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();
  const cards = doc.getElementById("dag-columns").querySelectorAll(".node-card");
  assert.match(cards[0].innerHTML, /Git status unknown/);
  assert.doesNotMatch(cards[0].innerHTML, /clean/);
  assert.match(cards[1].innerHTML, /clean/);
  assert.match(cards[2].innerHTML, /2 edited/);
  cards[0].click();
  await flush();
  const html = doc.getElementById("insp-body").innerHTML;
  assert.match(html, /Git status unknown/);
  assert.match(html, /unknown ahead/);
  assert.doesNotMatch(html, /0 ahead/);
});

test("Watchdog drawer renders cross-group DAG-incomparable overlaps and deduplicates same-group pairs", async () => {
  const { doc, flush } = createMockRuntime({
    dag_plan: {
      next_wave: ["ARCH-001"],
      active_hardware_busy: false,
      spec_same_group_overlaps: [
        { group: "Group 1", tickets: ["ARCH-001", "ARCH-002"] },
      ],
      spec_dag_incomparable_overlaps: [
        { groups: ["1", "1"], tickets: ["ARCH-002", "ARCH-001"] },
        { groups: ["1", "2"], tickets: ["ARCH-001", "ARCH-003"] },
      ],
    },
  });
  await flush();

  const html = doc.getElementById("tab-watchdog").innerHTML;
  assert.match(html, /Spec same-group overlaps: Group 1: ARCH-001 vs ARCH-002/);
  assert.match(html, /Spec DAG-incomparable overlaps: G1\/G2: ARCH-001 vs ARCH-003/);
  // Same-group pair must not be repeated inside the DAG-incomparable line
  const dagLine = html.split("Spec DAG-incomparable overlaps:")[1] || "";
  assert.doesNotMatch(dagLine, /ARCH-002/);
});

test("Classic DAG stacks attached remediation tickets directly under their causing ticket instead of a separate column", async () => {
  const { doc, flush } = createMockRuntime({
    nodes: [
      {
        id: "ARCH-001",
        kind: "ticket",
        title: "Core",
        owner: "Implementer",
        role_key: "implementer",
        provider: "antigravity",
        model: "gemini-4-hydrogen",
        thinking: "high",
        scope: "Owns: a.cpp",
        depends_on: [],
        group_index: 1,
        group_name: "Group 1",
        parallel: false,
        status: "failed",
        attached_to: "",
        runs: [],
        git: { exists: true, ahead_count: 0, dirty_count: 0, commits: [] },
      },
      {
        id: "ARCH-001-FIX",
        kind: "ticket",
        title: "Task / Remediation (ARCH-001-FIX)",
        owner: "Implementer",
        role_key: "implementer",
        provider: "antigravity",
        model: "gemini-4-hydrogen",
        thinking: "high",
        scope: "Dispatched during orchestrator run.",
        depends_on: [],
        group_index: 1,
        group_name: "Group 1",
        parallel: false,
        status: "completed",
        attached_to: "ARCH-001",
        runs: [],
        git: { exists: true, ahead_count: 0, dirty_count: 0, commits: [] },
      },
    ],
    edges: [],
  });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();

  const dag = doc.getElementById("dag-columns");
  const cols = dag.querySelectorAll(".dag-col");
  assert.equal(cols.length, 1, "Attached remediation must not spawn a separate column");

  const stack = dag.querySelector('.node-stack[data-parent-id="ARCH-001"]');
  assert.ok(stack, "Parent ticket with remediation must render inside a .node-stack");
  const attachedCard = stack.querySelector('.attached-children .node-card.is-attached[data-id="ARCH-001-FIX"]');
  assert.ok(attachedCard, "Remediation ticket must be stacked inside .attached-children under its causing ticket");
  assert.match(attachedCard.innerHTML, /Remediation for.*ARCH-001/);
});

test("PR Auto-Start is reachable with 0 open PRs and feedback banners remain visible when PR list is empty", async () => {
  const { doc, apiCalls, flush } = createMockRuntime(
    {
      project: {
        id: "the-winds-of-murim",
        name: "the-winds-of-murim",
        display_name: "zunsxl/the-winds-of-murim",
        path: "/tmp/the-winds-of-murim",
        orch_dir: "/tmp/the-winds-of-murim/Saved/Logs/orchestrator",
        github_slug: "zunsxl/the-winds-of-murim",
        local_cloned: true,
        version: "",
        versions: [],
        version_source: "github",
        version_meta: {},
      },
      github_prs: { checked_utc: "2026-12-14T00:00:00Z", repo: "zunsxl/the-winds-of-murim", prs: [], error: "" },
      nodes: [],
      edges: [],
    },
    async ({ url }) => {
      if (url.startsWith("/api/github/prs")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ checked_utc: "2026-12-14T00:00:00Z", repo: "zunsxl/the-winds-of-murim", prs: [], error: "" }),
        };
      }
      return undefined;
    }
  );
  await flush();

  const prBar = doc.getElementById("pr-launch-bar");
  assert.equal(prBar.style.display, "flex", "PR bar must remain visible on GitHub toolkit repos with 0 open PRs");
  assert.match(prBar.innerHTML, /No Open Spec PRs/);
  const pmToggle = prBar.querySelector('.stage-auto-start-input[data-stage-id="PRODUCT-MANAGER"]');
  assert.ok(pmToggle, "Auto-start PRs toggle must be reachable before any PR opens");
  pmToggle.checked = true;
  pmToggle.dispatchEvent({ type: "change" });
  await flush();

  const autoCall = apiCalls.find((c) => c.url === "/api/automation" && c.method === "POST");
  assert.ok(autoCall, "Toggling empty-state PR Auto-start must POST /api/automation");
  assert.equal(autoCall.body.stage, "PRODUCT-MANAGER");
  assert.equal(autoCall.body.enabled, true);
  assert.match(prBar.innerHTML, /Auto-start enabled/, "Feedback banner must be visible when prs.length === 0");
});

test("Stage Action forwards node.branch, supports Resume & Stop, and 3D Glass HUD surfaces stage ID + truncation/alert badges", async () => {
  const { doc, apiCalls, flush } = createMockRuntime({
    nodes: [
      {
        id: "ARCH-001",
        kind: "ticket",
        title: "Core Engine",
        owner: "Implementer",
        role_key: "implementer",
        provider: "antigravity",
        model: "gemini-4-hydrogen",
        thinking: "high",
        scope: "Core",
        depends_on: [],
        group_index: 1,
        group_name: "Group 1",
        parallel: false,
        status: "failed",
        branch: "v0.2.0-impl-ARCH-001",
        output_truncated: true,
        exit_reason: "output_token_limit",
        stopped_by_user: false,
        runs: [{ run_id: "r1", exit_code: 1, output_truncated: true, exit_reason: "output_token_limit", rel_path: "v0.2.0/ARCH-001.log" }],
        git: { exists: true, ahead_count: 0, dirty_count: 0, commits: [] },
      },
      {
        id: "ARCH-002",
        kind: "ticket",
        title: "Shader Pass",
        owner: "Technical Artist",
        role_key: "technical-artist",
        provider: "openai-codex",
        model: "gpt-6.3-astra",
        thinking: "high",
        scope: "Art",
        depends_on: ["ARCH-001"],
        group_index: 2,
        group_name: "Group 2",
        parallel: false,
        status: "running",
        branch: "v0.2.0-impl-ARCH-002",
        active_meta: { stall_sec: 600, max_wall_sec: 3600, attempt: 2 },
        live: { elapsed_sec: 900, idle_sec: 480, fs_idle_sec: 480, bridge_rescues: 1, pattern_alerts: ["QUOTA_429"] },
        runs: [{ run_id: "r2", exit_code: null, rel_path: "v0.2.0/ARCH-002.log" }],
        git: { exists: true, ahead_count: 0, dirty_count: 1, commits: [] },
      },
      {
        id: "ARCH-003",
        kind: "ticket",
        title: "Stopped Task",
        owner: "Implementer",
        role_key: "implementer",
        provider: "antigravity",
        model: "gemini-4-hydrogen",
        thinking: "high",
        scope: "Stopped",
        depends_on: [],
        group_index: 1,
        group_name: "Group 1",
        parallel: false,
        status: "failed",
        branch: "v0.2.0-impl-ARCH-003",
        stopped_by_user: true,
        exit_reason: "stopped_by_user",
        runs: [{ run_id: "r3", exit_code: -15, stopped_by_user: true, rel_path: "v0.2.0/ARCH-003.log" }],
        git: { exists: false },
      },
    ],
    edges: [{ from: "ARCH-001", to: "ARCH-002", active: false, done: false }],
  });
  await flush();

  // 1. Default 3D Studio Glass HUD surfaces target stage ID, ALERT badge, and TRUNCATED badge
  const hudModelLabel = doc.getElementById("glass-hud-model-label").textContent;
  assert.match(hudModelLabel, /Model \(ARCH-002\):/, "Glass HUD label must identify the targeted stage ID");
  const hudBody = doc.getElementById("glass-hud-body").innerHTML;
  assert.match(hudBody, /1 ALERT/, "Glass HUD must display live watchdog pattern_alerts badge");
  assert.match(hudBody, /⚠ TRUNCATED/, "Glass HUD must display output token truncation warning");

  // 2. Classic DAG displays stall warning (⚠ idle) & stopped_by_user indicator
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();
  const dag = doc.getElementById("dag-columns");
  assert.match(dag.innerHTML, /⚠ idle 480s/, "High idle ratio (>=70% stall_sec) must display stall warning prefix");
  assert.match(dag.innerHTML, /Exit -15 • stopped/, "User-stopped card must display stopped reason");

  // 3. Clicking Resume on ARCH-001 forwards exact node.branch (v0.2.0-impl-ARCH-001, NOT -spec) and action="resume"
  const resumeBtn = dag.querySelector('.btn-stage-resume[data-stage-id="ARCH-001"]');
  assert.ok(resumeBtn && !resumeBtn.disabled, "Failed ticket Resume button must be enabled");
  resumeBtn.click();
  await flush();
  const resumeCall = apiCalls.find((c) => c.url === "/api/stage/action" && c.body?.stage_id === "ARCH-001" && c.body?.action === "resume");
  assert.ok(resumeCall, "Resume click must POST action=resume");
  assert.equal(resumeCall.body.branch, "v0.2.0-impl-ARCH-001", "Ticket action must send node.branch, not -spec");

  // 4. Clicking Stop on running ARCH-002 forwards action="stop" and exact node.branch
  const stopBtn = dag.querySelector('.btn-stage-stop[data-stage-id="ARCH-002"]');
  assert.ok(stopBtn && !stopBtn.disabled, "Running ticket Stop button must be enabled");
  stopBtn.click();
  await flush();
  const stopCall = apiCalls.find((c) => c.url === "/api/stage/action" && c.body?.stage_id === "ARCH-002" && c.body?.action === "stop");
  assert.ok(stopCall, "Stop click must POST action=stop");
  assert.equal(stopCall.body.branch, "v0.2.0-impl-ARCH-002");
});

test("Auto-start busy guard blocks duplicate POSTs while in flight and project switch clears uiModelEdits", async () => {
  let resolveSlowAuto = null;
  let serverSaArmed = false;
  const { doc, apiCalls, flush } = createMockRuntime({}, async ({ url, method, baseState }) => {
    if (url === "/api/automation" && method === "POST") {
      return await new Promise((resolve) => {
        resolveSlowAuto = () => {
          serverSaArmed = true;
          resolve({
            ok: true,
            status: 200,
            json: async () => ({
              enabled: false,
              stages: {
                "PRODUCT-MANAGER": false,
                "SOFTWARE-ARCHITECT": true,
                ORCHESTRATOR: false,
                "STAGE1-GATES": false,
                "REVIEW-DESIGN": false,
                "REVIEW-ART": false,
                "CODE-REVIEW": false,
                "RELEASE-LOCK": false,
              },
              last_event: null,
            }),
          });
        };
      });
    }
    if (url.startsWith("/api/state")) {
      const st = baseState();
      if (url.includes("project=other-proj")) {
        st.project = { ...st.project, id: "other-proj", name: "other-proj" };
        st.run_overrides = {};
      }
      st.automation = {
        ...st.automation,
        stages: { ...(st.automation && st.automation.stages), "SOFTWARE-ARCHITECT": serverSaArmed },
      };
      return { ok: true, status: 200, json: async () => st };
    }
    return undefined;
  });
  await flush();

  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();
  const dag = doc.getElementById("dag-columns");
  const saToggle = dag.querySelector('.stage-auto-start-input[data-stage-id="SOFTWARE-ARCHITECT"]');
  assert.ok(saToggle);
  saToggle.checked = true;
  saToggle.dispatchEvent({ type: "change" });
  await flush();

  // Mid-flight /api/state refresh must NOT revert the optimistic toggle or re-enable it while POST is pending
  doc.getElementById("btn-refresh").click();
  await flush();
  const midFlightToggle = doc.getElementById("dag-columns").querySelector('.stage-auto-start-input[data-stage-id="SOFTWARE-ARCHITECT"]');
  assert.ok(midFlightToggle && midFlightToggle.checked && midFlightToggle.disabled, "Mid-flight poll must preserve busy optimistic checked & disabled state");

  // Triggering a second change while slow POST is in flight must NOT issue a duplicate POST
  midFlightToggle.checked = false;
  midFlightToggle.dispatchEvent({ type: "change" });
  await flush();
  const autoPosts = apiCalls.filter((c) => c.url === "/api/automation" && c.method === "POST");
  assert.equal(autoPosts.length, 1, "autoStartBusy must prevent overlapping /api/automation POSTs");

  resolveSlowAuto();
  await flush();
  const settledToggle = doc.getElementById("dag-columns").querySelector('.stage-auto-start-input[data-stage-id="SOFTWARE-ARCHITECT"]');
  assert.ok(settledToggle && settledToggle.checked && !settledToggle.disabled, "Toggle must re-enable cleanly after POST settles");

  // Switching projects must clear uiModelEdits so Project A custom selection never leaks to Project B
  const modelSel = doc.getElementById("dag-columns").querySelector('.pr-sel-model[data-role="implementer"]');
  if (modelSel) {
    modelSel.value = "gpt-6.3-astra";
    modelSel.dispatchEvent({ type: "change" });
    await flush();
  }
  const projSel = doc.getElementById("project-select");
  projSel.innerHTML = `<option value="the-winds-of-murim">twom</option><option value="other-proj">other</option>`;
  projSel.value = "other-proj";
  projSel.dispatchEvent({ type: "change" });
  await flush();
  const otherStart = doc.getElementById("dag-columns").querySelector('.btn-stage-start[data-stage-id="ARCH-001"]');
  if (otherStart) {
    otherStart.click();
    await flush();
    const startAfterSwitch = apiCalls.filter((c) => c.url === "/api/stage/action" && c.body?.stage_id === "ARCH-001").pop();
    assert.ok(startAfterSwitch);
    assert.notEqual(startAfterSwitch.body.model, "gpt-6.3-astra", "Project switch must clear previous project's uiModelEdits");
  }
});

test("REVIEW-DESIGN and REVIEW-ART render remediation passes toggle in DAG, Inspector, and 3D Glass HUD and recover on error", async () => {
  const mkStage = (id, col, grp, roleKey, owner) => ({
    id,
    kind: "milestone",
    title: id,
    owner,
    role_key: roleKey,
    group_index: col,
    group_name: grp,
    parallel: col === 5,
    status: "pending",
    depends_on: [],
    runs: [],
    git: { exists: false, dirty_count: 0, commits: [] },
  });

  const extraNodes = [
    mkStage("PRODUCT-MANAGER", 0, "Product Manager", "product-manager", "Product Manager"),
    mkStage("SOFTWARE-ARCHITECT", 1, "Software Architect", "software-architect", "Software Architect"),
    mkStage("STAGE1-GATES", 5, "Stage 1: Gates & Visual Review", "orchestrator", "Orchestrator"),
    mkStage("REVIEW-DESIGN", 5, "Stage 1: Gates & Visual Review", "designer", "Designer"),
    mkStage("REVIEW-ART", 5, "Stage 1: Gates & Visual Review", "art-reviewer", "Art Reviewer"),
    mkStage("CODE-REVIEW", 6, "Stage 2: Code Review", "code-reviewer", "Code Reviewer"),
    mkStage("RELEASE-LOCK", 7, "Release Gate", "orchestrator", "Orchestrator"),
  ];

  let failRemPost = false;
  const { doc, apiCalls, flush } = createMockRuntime({ nodes: extraNodes, edges: [] }, ({ url, method, body }) => {
    if (url === "/api/automation" && method === "POST" && Object.prototype.hasOwnProperty.call(body || {}, "remediation_passes") && failRemPost) {
      return { ok: false, status: 500, json: async () => ({ error: "Simulated remediation save error" }) };
    }
    return undefined;
  });
  await flush();

  // 1. 3D Glass HUD renders compact pass-count toggle on PRODUCT-MANAGER, SOFTWARE-ARCHITECT, REVIEW-DESIGN, and REVIEW-ART
  doc.querySelector('.glass-hud-tab[data-hud-tab="all"]').click();
  await flush();
  const hudBody = doc.getElementById("glass-hud-body");
  assert.ok(hudBody.querySelector('.stage-remediation-row.compact[data-remediation-stage="PRODUCT-MANAGER"]'));
  assert.ok(hudBody.querySelector('.stage-remediation-row.compact[data-remediation-stage="SOFTWARE-ARCHITECT"]'));
  assert.ok(hudBody.querySelector('.stage-remediation-row.compact[data-remediation-stage="REVIEW-DESIGN"]'));
  assert.ok(hudBody.querySelector('.stage-remediation-row.compact[data-remediation-stage="REVIEW-ART"]'));
  assert.equal(hudBody.querySelector('.stage-remediation-row[data-remediation-stage="STAGE1-GATES"]'), null);
  assert.equal(hudBody.querySelector('.stage-remediation-row[data-remediation-stage="CODE-REVIEW"]'), null);

  // 2. Classic DAG renders full pass-count toggle on PRODUCT-MANAGER, SOFTWARE-ARCHITECT, REVIEW-DESIGN, and REVIEW-ART
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  await flush();
  const dag = doc.getElementById("dag-columns");
  assert.ok(dag.querySelector('.stage-remediation-row[data-remediation-stage="PRODUCT-MANAGER"]'));
  assert.ok(dag.querySelector('.stage-remediation-row[data-remediation-stage="SOFTWARE-ARCHITECT"]'));
  assert.ok(dag.querySelector('.stage-remediation-row[data-remediation-stage="REVIEW-DESIGN"]'));
  assert.ok(dag.querySelector('.stage-remediation-row[data-remediation-stage="REVIEW-ART"]'));
  for (const nonVisual of ["STAGE1-GATES", "CODE-REVIEW", "RELEASE-LOCK"]) {
    assert.equal(
      dag.querySelector(`.stage-remediation-row[data-remediation-stage="${nonVisual}"]`),
      null,
      `${nonVisual} must not render remediation passes toggle`
    );
  }

  // 2b. Change PRODUCT-MANAGER to 2 passes and SOFTWARE-ARCHITECT to 0 passes in DAG
  dag.querySelector('.stage-remediation-btn[data-stage-id="PRODUCT-MANAGER"][data-passes="2"]').click();
  await flush();
  assert.ok(
    apiCalls.find((c) => c.url === "/api/automation" && c.method === "POST" && c.body?.stage === "PRODUCT-MANAGER" && c.body?.remediation_passes === 2),
    "Expected POST /api/automation with remediation_passes=2 for PRODUCT-MANAGER"
  );
  dag.querySelector('.stage-remediation-btn[data-stage-id="SOFTWARE-ARCHITECT"][data-passes="0"]').click();
  await flush();
  assert.ok(
    apiCalls.find((c) => c.url === "/api/automation" && c.method === "POST" && c.body?.stage === "SOFTWARE-ARCHITECT" && c.body?.remediation_passes === 0),
    "Expected POST /api/automation with remediation_passes=0 for SOFTWARE-ARCHITECT"
  );
  assert.equal(dag.querySelector('.stage-remediation-row[data-remediation-stage="SOFTWARE-ARCHITECT"]').dataset.passes, "0");

  // 3. Change REVIEW-DESIGN to 3 passes in DAG
  const designBtn3 = dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="3"]');
  assert.ok(designBtn3, "Expected pass=3 button for REVIEW-DESIGN");
  designBtn3.click();
  await flush();

  const designCall = apiCalls.find(
    (c) => c.url === "/api/automation" && c.method === "POST" && c.body?.stage === "REVIEW-DESIGN" && c.body?.remediation_passes === 3
  );
  assert.ok(designCall, "Expected POST /api/automation with remediation_passes=3 for REVIEW-DESIGN");
  assert.ok(
    dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="3"]').classList.contains("active"),
    "REVIEW-DESIGN pass=3 button should be active"
  );

  // 4. Change REVIEW-ART to 0 passes in DAG
  const artBtn0 = dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-ART"][data-passes="0"]');
  assert.ok(artBtn0, "Expected pass=0 button for REVIEW-ART");
  artBtn0.click();
  await flush();

  const artRow = dag.querySelector('.stage-remediation-row[data-remediation-stage="REVIEW-ART"]');
  assert.equal(artRow.dataset.passes, "0");
  assert.equal(artRow.classList.contains("has-passes"), false, "0 passes should clear .has-passes highlight");

  // 5. Open Inspector for REVIEW-DESIGN and change to 2 passes
  dag.querySelector('.node-card[data-id="REVIEW-DESIGN"]').click();
  await flush();
  const insp = doc.getElementById("insp-body");
  assert.ok(
    insp.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="3"]').classList.contains("active"),
    "Inspector must reflect REVIEW-DESIGN=3"
  );
  insp.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="2"]').click();
  await flush();
  assert.ok(
    dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="2"]').classList.contains("active"),
    "DAG must sync when updated from Inspector"
  );

  // 6. Error rollback preserves previous active pass count
  failRemPost = true;
  dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="5"]').click();
  await flush();
  assert.ok(
    dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="2"]').classList.contains("active"),
    "Failed POST must roll back active pass button to 2"
  );
  assert.equal(
    dag.querySelector('.stage-remediation-btn[data-stage-id="REVIEW-DESIGN"][data-passes="5"]').classList.contains("active"),
    false
  );
});

test("Every provider/model/thinking selector is strictly limited to /models catalog and per-model thinking levels", async () => {
  const restrictedCatalog = {
    providers: {
      antigravity: ["gemini-4-neon"],
      "opencode-go": ["deepseek-v4.1-flash"],
    },
    model_thinking_levels: {
      "antigravity/gemini-4-neon": ["low", "medium", "high", "xhigh"],
      "opencode-go/deepseek-v4.1-flash": ["low", "high", "max"],
    },
    thinking_levels: ["low", "medium", "high", "xhigh", "max"],
    scoped: true,
    defaults: {
      "product-manager": { provider: "unlisted-prov", model: "unlisted-model", thinking: "off" },
      "software-architect": { provider: "antigravity", model: "gemini-4-hydrogen", thinking: "minimal" },
      "architect-cold-review": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      implementer: { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: "medium" },
    },
    builtin_defaults: {},
    saved_defaults: {},
    defaults_path: "~/.config/agent-workflow-monitor/default-models.json",
  };

  const { doc, flush } = createMockRuntime({}, ({ url }) => {
    if (url.startsWith("/api/models")) {
      return { ok: true, status: 200, json: async () => restrictedCatalog };
    }
    if (url.startsWith("/api/pm-chat")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          busy: false,
          messages: [],
          defaults: { provider: "unlisted-prov", model: "unlisted-model", thinking: "off" },
        }),
      };
    }
    return undefined;
  });
  await flush();

  const optVals = (selEl) => selEl.querySelectorAll("option").map((o) => o.value);

  // 1. DAG stage card selector for SOFTWARE-ARCHITECT: unlisted model 'gemini-4-hydrogen' & thinking 'minimal' must NOT appear
  const archCard = doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]');
  assert.ok(archCard, "Expected SOFTWARE-ARCHITECT DAG card");
  const archProv = archCard.querySelector('.pr-sel-provider[data-role="software-architect"]');
  const archMod = archCard.querySelector('.pr-sel-model[data-role="software-architect"]');
  const archThink = archCard.querySelector('.pr-sel-thinking[data-role="software-architect"]');
  assert.deepEqual(optVals(archProv), ["antigravity", "opencode-go"]);
  assert.deepEqual(optVals(archMod), ["gemini-4-neon"]);
  assert.deepEqual(optVals(archThink), ["low", "medium", "high", "xhigh"]);
  assert.equal(archMod.value, "gemini-4-neon");
  assert.equal(archThink.value, "low", "minimal must clamp to nearest supported level 'low'");

  // 2. Switching provider on DAG card to opencode-go updates model & thinking options strictly to deepseek-v4.1-flash's levels
  archProv.value = "opencode-go";
  archProv.dispatchEvent({ type: "change" });
  await flush();
  const archCardAfter = doc.getElementById("dag-columns").querySelector('.node-card[data-id="SOFTWARE-ARCHITECT"]');
  assert.deepEqual(
    optVals(archCardAfter.querySelector('.pr-sel-model[data-role="software-architect"]')),
    ["deepseek-v4.1-flash"]
  );
  assert.deepEqual(
    optVals(archCardAfter.querySelector('.pr-sel-thinking[data-role="software-architect"]')),
    ["low", "high", "max"]
  );

  // 3. Default Models drawer must never list unlisted providers/models/thinking levels
  doc.getElementById("btn-default-models").click();
  await flush();
  const drawer = doc.getElementById("defaults-drawer-body");
  const pmRow = drawer.querySelector('.defaults-role-row[data-default-role="product-manager"]');
  assert.ok(pmRow, "Expected product-manager row in Default Models drawer");
  assert.deepEqual(optVals(pmRow.querySelector(".def-sel-provider")), ["antigravity", "opencode-go"]);
  assert.deepEqual(optVals(pmRow.querySelector(".def-sel-model")), ["gemini-4-neon"]);
  assert.deepEqual(optVals(pmRow.querySelector(".def-sel-thinking")), ["low", "medium", "high", "xhigh"]);

  const implRow = drawer.querySelector('.defaults-role-row[data-default-role="implementer"]');
  assert.ok(implRow, "Expected implementer row in Default Models drawer");
  assert.deepEqual(optVals(implRow.querySelector(".def-sel-thinking")), ["low", "high", "max"]);
  assert.equal(implRow.querySelector(".def-sel-thinking").value, "high", "medium must clamp to 'high' for deepseek-v4.1-flash");
  const orchCard = doc.getElementById("dag-columns").querySelector('.node-card[data-id="ORCHESTRATOR"]');
  assert.ok(orchCard, "Expected ORCHESTRATOR DAG card");
  const orchPicker = orchCard.querySelector('.node-model-picker[data-role="orchestrator"]');
  assert.ok(orchPicker, "ORCHESTRATOR card must render its bounded escalation model picker");
  assert.match(orchPicker.innerHTML, /Escalation Model \(orchestrator\)/);

  // 4. PM Chat selectors must also clamp unlisted defaults strictly to catalog
  assert.deepEqual(optVals(doc.getElementById("pm-sel-provider")), ["antigravity", "opencode-go"]);
  assert.deepEqual(optVals(doc.getElementById("pm-sel-model")), ["gemini-4-neon"]);
  assert.deepEqual(optVals(doc.getElementById("pm-sel-thinking")), ["low", "medium", "high", "xhigh"]);
});

test("Overseer sits outside the pipeline DAG, renders wake/sleep gates and model pickers, and dispatches /api/overseer/action", async () => {
  const overseerState = {
    status: "awake",
    project_id: "the-winds-of-murim",
    version: "v0.2.0",
    pr_number: 42,
    branch: "v0.2.0-spec",
    woken_utc: "2026-12-14T18:00:00Z",
    woken_reason: "product_manager_pr_grab",
    slept_utc: null,
    slept_reason: "",
    last_heartbeat_utc: "2026-12-14T18:05:00Z",
    last_turn_utc: "2026-12-14T18:02:00Z",
    last_verdict: "HEALTHY",
    last_summary: "All active stages progressing normally; zero interventions required.",
    turn_count: 1,
    intervention_count: 0,
    delegation_count: 0,
    busy: false,
    elapsed_sec: 0,
    live_output: "",
    release_lock_completed: false,
    pr_merged_confirmed: false,
    model_cfg: { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: "high" },
    remediator_cfg: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
    journal: [
      {
        type: "wake",
        utc: "2026-12-14T18:00:00Z",
        reason: "product_manager_pr_grab",
        summary: "Overseer awoken (product_manager_pr_grab) for v0.2.0 PR #42",
      },
    ],
  };

  const modelsCatalog = {
    models: [
      { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: true, thinking_levels: ["low", "high", "max"] },
      { provider: "antigravity", model: "gemini-4-neon", thinking: true, thinking_levels: ["low", "medium", "high", "xhigh"] },
      { provider: "openai-codex", model: "gpt-6.3-astra", thinking: true, thinking_levels: ["low", "medium", "high", "max"] },
    ],
    providers: {
      "opencode-go": ["deepseek-v4.1-flash"],
      antigravity: ["gemini-4-neon"],
      "openai-codex": ["gpt-6.3-astra"],
    },
    model_thinking_levels: {
      "opencode-go/deepseek-v4.1-flash": ["low", "high", "max"],
      "antigravity/gemini-4-neon": ["low", "medium", "high", "xhigh"],
      "openai-codex/gpt-6.3-astra": ["low", "medium", "high", "max"],
    },
    defaults: {
      overseer: { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: "high" },
      "overseer-remediator": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
    },
    saved_defaults: {},
  };

  const { doc, apiCalls, flush } = createMockRuntime(
    { overseer: overseerState },
    async ({ url, method, body }) => {
      if (url.startsWith("/api/models")) {
        return { ok: true, status: 200, json: async () => modelsCatalog };
      }
      if (url === "/api/overseer/action" && method === "POST") {
        if (body.action === "sleep") overseerState.status = "sleeping";
        if (body.action === "wake") overseerState.status = "awake";
        return { ok: true, status: 200, json: async () => ({ ok: true, action: body.action, overseer: overseerState }) };
      }
      return undefined;
    }
  );
  await flush();

  // 1. External Overseer strip is visible outside the pipeline DAG
  const strip = doc.getElementById("overseer-strip");
  assert.notEqual(strip.style.display, "none", "Overseer strip should be visible for active version");
  assert.match(strip.innerHTML, /AWAKE · WATCHING/);
  assert.match(strip.innerHTML, /PR #42 · v0\.2\.0/);
  assert.match(strip.innerHTML, /deepseek-v4\.1-flash/);
  assert.match(strip.innerHTML, /Release Lock/);
  assert.match(strip.innerHTML, /PR Merged/);

  // 2. Overseer must NOT appear as a pipeline stage card in Classic DAG
  const dagCols = doc.getElementById("dag-columns");
  assert.equal(dagCols.querySelector('[data-id="OVERSEER"]'), null, "Overseer must sit outside the pipeline DAG");

  // 3. Clicking Inspect opens Overseer drawer with journal and model pickers
  const inspectBtn = strip.querySelector('[data-overseer-action="inspect"]');
  assert.ok(inspectBtn);
  inspectBtn.click();
  await flush();
  const drawer = doc.getElementById("overseer-drawer");
  assert.ok(!drawer.classList.contains("collapsed"), "Overseer drawer should open on Inspect click");
  const drawerBody = doc.getElementById("overseer-drawer-body");
  assert.match(drawerBody.innerHTML, /product_manager_pr_grab/);
  assert.match(drawerBody.innerHTML, /Control-Plane Only/);
  assert.equal(drawerBody.querySelector('.pr-sel-model[data-role="overseer"]'), null, "Retired overseer model picker must not render in drawer");
  assert.equal(drawerBody.querySelector('.pr-sel-model[data-role="overseer-remediator"]'), null, "Retired escalation remediator model picker must not render in drawer");

  // 4. Clicking Check Now posts to /api/overseer/action with CSRF token
  const checkBtn = strip.querySelector('[data-overseer-action="check"]');
  assert.ok(checkBtn);
  checkBtn.click();
  await flush();
  const checkCall = apiCalls.find((c) => c.url === "/api/overseer/action" && c.method === "POST" && c.body?.action === "check");
  assert.ok(checkCall, "Expected POST /api/overseer/action with action=check");
  assert.equal(checkCall.headers["X-CSRF-Token"], "test-csrf-token");

  // 5. Clicking Sleep posts action=sleep and updates status pill
  const sleepBtn = strip.querySelector('[data-overseer-action="sleep"]');
  assert.ok(sleepBtn);
  sleepBtn.click();
  await flush();
  const sleepCall = apiCalls.find((c) => c.url === "/api/overseer/action" && c.method === "POST" && c.body?.action === "sleep");
  assert.ok(sleepCall, "Expected POST /api/overseer/action with action=sleep");
  assert.match(strip.innerHTML, /SLEEPING/);

  // Close drawer
  doc.getElementById("btn-overseer-close").click();
  assert.ok(drawer.classList.contains("collapsed"));
});

test("What's Happening button opens plain-English activity drawer and fetches /api/activity", async () => {
  const activityPayload = {
    generated_utc: "2026-12-15T00:50:00Z",
    project_id: "demo",
    project_name: "Demo Project",
    version: "v0.2.2",
    tone: "running",
    headline: "ORCHESTRATOR is actively running v0.2.2",
    summary: "ORCHESTRATOR is currently: Rebuilding git worktree for ARCH-003 (v0.2.2-impl-ARCH-003). Overall progress: 9 of 13 tasks done (69%).",
    progress: { completed: 9, total: 13, running: 1, ready: 1, blocked: 3, failed: 0, pct: 69 },
    active_work: [
      {
        id: "ORCHESTRATOR",
        kind: "pipeline",
        title: "Execution Pipeline Handoff (v0.2.2)",
        role: "Orchestrator",
        branch: "v0.2.2-impl",
        elapsed: "4m 10s",
        what_it_is_doing: "Rebuilding git worktree for ARCH-003 (v0.2.2-impl-ARCH-003) and pulling Git LFS assets",
        current_steps: [
          {
            summary: "Rebuilding git worktree for ARCH-003 (v0.2.2-impl-ARCH-003) and pulling Git LFS assets",
            category: "git",
            pid: "439229",
            etime: "00:40",
            raw: "git worktree add ../twom-ARCH-003 v0.2.2-impl-ARCH-003",
          },
        ],
        log_rel_path: "v0.2.2/ORCHESTRATOR-test.log",
      },
    ],
    overseer: {
      status: "intervening",
      busy: true,
      badge: "Inspecting (read-only)",
      summary: "Checking on a watchdog alert (45s). It is only reading logs/status right now — no interventions have been taken.",
      is_read_only_inspection: true,
      current_steps: [{ summary: "Inspecting live processes, git status, and pipeline logs (read-only health check)" }],
      last_findings: "",
      log_rel_path: "v0.2.2/overseer/current-turn.log",
    },
    blockers: [],
    up_next: ["Verify & merge completed ticket(s): ARCH-003", "Ready to start next: ARCH-009"],
    recent_milestones: ["ARCH-008 (merged)", "REM0-TA-SYNC (merged)"],
  };

  let failure = false;
  const { doc, apiCalls, flush } = createMockRuntime({
    project: { id: "demo", name: "Demo Project", version: "v0.2.2", versions: ["v0.2.2"] },
  }, async ({ url }) => {
    if (url.startsWith("/api/activity")) {
      if (failure) return { ok: false, status: 503 };
      return { ok: true, status: 200, json: async () => ({ ...activityPayload }) };
    }
    return undefined;
  });
  await flush();

  const btn = doc.getElementById("btn-activity-summary");
  const drawer = doc.getElementById("activity-drawer");
  assert.ok(btn, "Expected What's Happening topbar button");
  assert.ok(drawer, "Expected activity-drawer element");
  assert.ok(drawer.classList.contains("collapsed"), "Activity drawer should start collapsed");

  btn.click();
  await flush();

  assert.ok(!drawer.classList.contains("collapsed"), "Activity drawer should open on click");
  assert.ok(apiCalls.some((c) => c.url.startsWith("/api/activity")), "Expected GET /api/activity fetch");
  const body = doc.getElementById("activity-drawer-body");
  assert.match(body.innerHTML, /ORCHESTRATOR is actively running v0\.2\.2/);
  assert.match(body.innerHTML, /Rebuilding git worktree for ARCH-003/);
  assert.match(body.innerHTML, /Inspecting \(read-only\)/);
  assert.match(body.innerHTML, /Ready to start next: ARCH-009/);
  assert.match(body.innerHTML, /1 ticket running/);
  assert.match(body.innerHTML, /Active pipeline agents \(1\)/);

  const refresh = doc.getElementById("btn-activity-refresh");
  failure = true;
  refresh.click();
  await flush();
  assert.match(body.innerHTML, /Failed to load live briefing: HTTP 503/);
  assert.match(body.innerHTML, /stale/);
  assert.doesNotMatch(body.innerHTML, /ORCHESTRATOR is actively running/);
  failure = false;
  activityPayload.project_id = "other";
  refresh.click();
  await flush();
  assert.match(body.innerHTML, /mismatched project/);
  assert.doesNotMatch(body.innerHTML, /ORCHESTRATOR is actively running/);
  activityPayload.project_id = "demo";
  activityPayload.generated_utc = "2026-12-15T00:30:00Z";
  refresh.click();
  await flush();
  assert.match(body.innerHTML, /Stale briefing received/);
  activityPayload.generated_utc = "2026-12-15T00:55:00Z";
  refresh.click();
  await flush();
  assert.doesNotMatch(body.innerHTML, /Failed to load/);
  assert.match(body.innerHTML, /ORCHESTRATOR is actively running/);

  doc.getElementById("btn-activity-close").click();
  assert.ok(drawer.classList.contains("collapsed"), "Activity drawer should close on × click");
});

test("Activity drawer Inspect button selects stage without ReferenceError and project switch clears stale PRs", async () => {
  const stateByProject = {
    projA: {
      server_time_utc: "2026-12-15T10:00:00Z",
      project: { id: "projA", name: "projA", display_name: "org/projA", path: "/tmp/projA", orch_dir: "/tmp/projA/.orchestrator", version: "v0.2.0", versions: ["v0.2.0"], version_source: "github", local_cloned: true },
      projects: [
        { id: "projA", name: "projA", display_name: "org/projA", active_count: 1, watchdog_healthy: true, local_cloned: true },
        { id: "projB", name: "projB", display_name: "org/projB", active_count: 0, watchdog_healthy: false, local_cloned: true },
      ],
      summary: { total: 1, running: 1, completed: 0, ready: 0, blocked: 0, failed: 0, next_wave: 0 },
      watchdog: {},
      watchdog_health: { healthy: true, state: "RUNNING" },
      pipeline: { has_pipeline_runner: true },
      pipeline_state: {},
      role_defaults: { orchestrator: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" } },
      run_overrides: {},
      automation: { enabled: false, stages: {} },
      overseer: {
        status: "sleeping", busy: true, version: "v0.2.0", retry_after_ts: Math.floor(Date.now() / 1000) + 120,
        rate_limit_count: 2, release_lock_completed: false, pr_merged_confirmed: false, journal: [],
      },
      github_prs: { repo: "org/projA", prs: [{ number: 42, version: "v0.2.0", branch: "v0.2.0-spec", title: "Spec", url: "https://github.com/org/projA/pull/42", pipeline_status: "blocked", pipeline_error: "" }] },
      dag_plan: {}, ticks: [], alerts: [], processes: [], worktrees: [], groups: [],
      nodes: [
        { id: "ORCHESTRATOR", kind: "pipeline", title: "Orchestrator", owner: "Orchestrator", role_key: "orchestrator", status: "running", depends_on: [], runs: [], group_index: 0, group_name: "Orchestrator" },
        { id: "RELEASE-LOCK", kind: "milestone", title: "Release", owner: "Orchestrator", role_key: "orchestrator", status: "ready", launch_branch: "v0.2.0-impl", branch: "v0.2.0-impl", depends_on: ["ORCHESTRATOR"], runs: [], group_index: 1, group_name: "Release" },
      ],
      edges: [], timeline: [], previews: [],
    },
    projB: {
      server_time_utc: "2026-12-15T10:00:05Z",
      project: { id: "projB", name: "projB", display_name: "org/projB", path: "/tmp/projB", orch_dir: "/tmp/projB/.orchestrator", version: "", versions: [], version_source: "github", local_cloned: true },
      projects: [
        { id: "projA", name: "projA", display_name: "org/projA", active_count: 1, watchdog_healthy: true, local_cloned: true },
        { id: "projB", name: "projB", display_name: "org/projB", active_count: 0, watchdog_healthy: false, local_cloned: true },
      ],
      summary: { total: 0, running: 0, completed: 0, ready: 0, blocked: 0, failed: 0, next_wave: 0 },
      watchdog: {},
      watchdog_health: { healthy: false, state: "OFFLINE" },
      pipeline: { has_pipeline_runner: true },
      pipeline_state: {},
      role_defaults: {},
      run_overrides: {},
      automation: { enabled: false, stages: {} },
      overseer: { status: "sleeping", busy: false, version: "" },
      github_prs: { repo: "org/projB", prs: [] },
      dag_plan: {}, ticks: [], alerts: [], processes: [], worktrees: [], groups: [],
      nodes: [], edges: [], timeline: [], previews: [],
    },
  };
  let activeProj = "projA";
  const { doc, apiCalls, flush } = createMockRuntime(stateByProject.projA, async ({ url }) => {
    if (url.startsWith("/api/state")) {
      const m = url.match(/project=([^&]+)/);
      if (m) activeProj = decodeURIComponent(m[1]);
      return { ok: true, status: 200, json: async () => (stateByProject[activeProj] || stateByProject.projA) };
    }
    if (url.startsWith("/api/github/prs")) {
      return { ok: true, status: 200, json: async () => (stateByProject[activeProj] || stateByProject.projA).github_prs };
    }
    if (url.startsWith("/api/activity")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          generated_utc: "2026-12-15T10:00:01Z",
          project_id: "projA",
          project_name: "projA",
          version: "v0.2.0",
          tone: "running",
          headline: "ORCHESTRATOR is actively running v0.2.0",
          summary: "Running.",
          progress: { completed: 0, total: 1, running: 1, active_agents: 1, ready: 0, blocked: 0, failed: 0, pct: 0 },
          active_work: [{ id: "ORCHESTRATOR", kind: "pipeline", title: "Orchestrator", role: "Orchestrator", elapsed: "1m", what_it_is_doing: "Running", current_steps: [] }],
          overseer: { status: "sleeping", busy: false, badge: "Sleeping", summary: "Sleeping." },
          blockers: [], up_next: [], recent_milestones: [],
        }),
      };
    }
    if (url === "/api/stage/action") {
      return { ok: true, status: 200, json: async () => ({ ok: true, pid: 777 }) };
    }
    return undefined;
  });
  await flush();

  // 1. Blocked pipeline status renders "Pipeline Blocked" (not "Spec PR Ready")
  assert.match(doc.getElementById("pr-launch-bar").innerHTML, /Pipeline Blocked/);

  // 2. Overseer strip shows SLEEPING · STOPPING when status=sleeping && busy=true, and drawer disables Reset Journal + shows backoff
  assert.match(doc.getElementById("overseer-strip").innerHTML, /SLEEPING · STOPPING/);
  doc.getElementById("overseer-strip").querySelector('[data-overseer-action="inspect"]').click();
  await flush();
  const ovBody = doc.getElementById("overseer-drawer-body");
  assert.match(ovBody.innerHTML, /Rate-Limit Backoff/);
  const resetBtn = ovBody.querySelector('[data-overseer-drawer-act="reset"]');
  assert.ok(resetBtn && resetBtn.disabled, "Reset Journal must be disabled while Overseer turn is busy");

  // 3. Activity drawer Inspect button selects ORCHESTRATOR via selectStageNode without throwing ReferenceError
  doc.getElementById("btn-activity-summary").click();
  await flush();
  const inspectBtn = doc.getElementById("activity-drawer-body").querySelector('[data-activity-select-node="ORCHESTRATOR"]');
  assert.ok(inspectBtn);
  inspectBtn.click();
  await flush();
  assert.match(doc.getElementById("insp-id").innerHTML, /ORCHESTRATOR/);

  // 4. RELEASE-LOCK Start uses node.launch_branch ("v0.2.0-impl"), not activePr.branch ("v0.2.0-spec")
  doc.querySelector('.view-mode-btn[data-mode="dag"]').click();
  doc.getElementById("dag-columns").querySelector('.btn-stage-start[data-stage-id="RELEASE-LOCK"]').click();
  await flush();
  const stageCall = apiCalls.find((c) => c.url === "/api/stage/action");
  assert.ok(stageCall);
  assert.equal(stageCall.body.branch, "v0.2.0-impl");

  // 5. Switching to projB (0 open PRs) clears projA's PR #42 from PR launch bar
  const projSel = doc.getElementById("project-select");
  projSel.value = "projB";
  projSel.dispatchEvent({ type: "change" });
  await flush();
  assert.doesNotMatch(doc.getElementById("pr-launch-bar").innerHTML, /PR #42/);
});

test("Token & Cost Telemetry renders in usage strip and Overseer strip/drawer", async () => {
  const tokenSummary = {
    version: "v0.2.2",
    totals: {
      input: 120000,
      output: 15000,
      cache_read: 880000,
      cache_write: 0,
      total_tokens: 1015000,
      cost_usd: 0.42,
      cache_hit_pct: 88.0,
      max_context_tokens: 45000,
      wasted_tokens: 50000,
      wasted_cost_usd: 0.05,
      tracked_runs: 4,
    },
    by_source: {
      workers: { total_tokens: 900000, cost_usd: 0.40 },
      overseer: { total_tokens: 115000, cost_usd: 0.02, cache_hit_pct: 91.2, first_call_cache_hit_pct: 89.5, max_context_tokens: 18000, calls: 6, sessions: 1 },
      pm_chat: { total_tokens: 0, cost_usd: 0 },
    },
    by_stage: [],
    by_model: [],
  };
  const { doc, flush } = createMockRuntime({
    token_summary: tokenSummary,
    overseer: {
      status: "awake",
      version: "v0.2.2",
      pr_number: 24,
      busy: false,
      turn_count: 2,
      session_turn_count: 2,
      session_max_turns: 6,
      intervention_count: 0,
      delegation_count: 0,
      model_cfg: { provider: "opencode-go", model: "deepseek-v4.1-flash", thinking: "low" },
      remediator_cfg: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      token_usage: tokenSummary.by_source.overseer,
      journal: [],
    },
  });
  await flush();
  assert.match(doc.getElementById("usage-strip").innerHTML, /1\.0M tok/);
  assert.match(doc.getElementById("usage-strip").innerHTML, /\$0\.42/);
  assert.match(doc.getElementById("usage-strip").innerHTML, /88% cache hit/);
  assert.match(doc.getElementById("overseer-strip").innerHTML, /115K tok/);
  doc.getElementById("overseer-strip").querySelector('[data-overseer-action="inspect"]').click();
  await flush();
  assert.match(doc.getElementById("overseer-drawer-body").innerHTML, /Overseer Tokens/);
  assert.match(doc.getElementById("overseer-drawer-body").innerHTML, /2 \/ 6 turns/);
});

test("Upload Plan drawer lets user pick plan.md + provider/model/thinking and posts to /api/plan/upload", async () => {
  const uploadedPayloads = [];
  const { doc, flush } = createMockRuntime({}, async ({ url, method, body }) => {
    if (url.startsWith("/api/plan/status")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          project: "twom",
          available: true,
          suggested_version: "v0.2.4",
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          busy: false,
          run: null,
        }),
      };
    }
    if (url === "/api/plan/upload" && method === "POST") {
      uploadedPayloads.push(body);
      return {
        ok: true,
        status: 200,
        json: async () => ({
          project: "twom",
          available: true,
          suggested_version: "v0.2.4",
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          busy: true,
          run: {
            id: "plan-v0.2.4-1",
            status: "running",
            filename: body.filename,
            version: body.version || "v0.2.4",
            branch: `${body.version || "v0.2.4"}-spec`,
            provider: body.provider,
            model: body.model,
            thinking: body.thinking,
            log_tail: "Starting Software Architect...",
          },
        }),
      };
    }
    return undefined;
  });
  await flush();

  const btnOpen = doc.getElementById("btn-upload-plan");
  const drawer = doc.getElementById("plan-upload-drawer");
  assert.ok(btnOpen, "Upload Plan button exists in topbar");
  assert.ok(drawer.classList.contains("collapsed"), "drawer starts collapsed");

  btnOpen.click();
  await flush();
  assert.ok(!drawer.classList.contains("collapsed"), "drawer opens on click");

  const provSel = doc.getElementById("plan-sel-provider");
  const modSel = doc.getElementById("plan-sel-model");
  const thinkSel = doc.getElementById("plan-sel-thinking");
  assert.match(provSel.innerHTML, /antigravity/);
  assert.match(provSel.innerHTML, /openai-codex/);

  // Switch provider -> cascades model selection
  provSel.value = "openai-codex";
  provSel.dispatchEvent({ type: "change" });
  thinkSel.value = "medium";
  thinkSel.dispatchEvent({ type: "change" });

  // Simulate choosing plan.md
  const fileInput = doc.getElementById("plan-file-input");
  fileInput.files = [
    {
      name: "plan.md",
      size: 42,
      text: async () => "# My Plan\nAdd skill tree.\n",
    },
  ];
  fileInput.dispatchEvent({ type: "change" });
  await flush();

  const submitBtn = doc.getElementById("btn-plan-submit");
  assert.equal(submitBtn.disabled, false, "submit button enables once plan.md is loaded");

  doc.getElementById("plan-version-input").value = "v0.2.4";
  submitBtn.click();
  await flush();

  assert.equal(uploadedPayloads.length, 1);
  assert.equal(uploadedPayloads[0].filename, "plan.md");
  assert.equal(uploadedPayloads[0].version, "v0.2.4");
  assert.equal(uploadedPayloads[0].provider, "openai-codex");
  assert.equal(uploadedPayloads[0].thinking, "medium");
  assert.match(uploadedPayloads[0].content, /Add skill tree/);
  assert.match(doc.getElementById("plan-run-status").innerHTML, /v0\.2\.4-spec/);
  assert.match(doc.getElementById("plan-run-status").innerHTML, /running/);
});

test("Topbar pipeline switch flips cleanly between Standard and isolated Persistence pipeline with persistence and URL sync", async () => {
  const { doc, windowObj, storageStore, historyCalls, flush } = createMockRuntime();
  await flush();

  const shell = doc.querySelector(".app-shell");
  const modeSwitch = doc.getElementById("pipeline-mode-switch");
  const btnStd = modeSwitch.querySelector('[data-pipeline-mode="standard"]');
  const btnPers = modeSwitch.querySelector('[data-pipeline-mode="persistence"]');
  const persWorkspace = doc.getElementById("persistence-workspace");

  assert.equal(shell.dataset.pipelineMode, "standard", "defaults to standard pipeline mode");
  assert.ok(btnStd.classList.contains("active"));
  assert.ok(!btnPers.classList.contains("active"));
  assert.equal(windowObj.PersistencePipeline.isActive(), false);

  // Open a Standard-only drawer before flipping to verify it closes on switch
  doc.getElementById("btn-upload-plan").click();
  await flush();
  assert.ok(!doc.getElementById("plan-upload-drawer").classList.contains("collapsed"));

  // Flip to Persistence pipeline
  btnPers.click();
  await flush();

  assert.equal(shell.dataset.pipelineMode, "persistence");
  assert.ok(btnPers.classList.contains("active"));
  assert.equal(btnPers.getAttribute("aria-selected"), "true");
  assert.equal(btnStd.getAttribute("aria-selected"), "false");
  assert.equal(storageStore.get("awm.pipelineMode"), "persistence");
  assert.equal(historyCalls[historyCalls.length - 1], "/?pipeline=persistence");
  assert.equal(windowObj.PersistencePipeline.isActive(), true);
  assert.ok(doc.getElementById("plan-upload-drawer").classList.contains("collapsed"), "standard-only drawer closes when switching to persistence");
  assert.match(persWorkspace.innerHTML, /PERSISTENCE/);
  assert.match(persWorkspace.innerHTML, /Orchestrator/);
  assert.match(persWorkspace.innerHTML, /Auto PR Watch/);
  assert.doesNotMatch(persWorkspace.innerHTML, /Codex Persistent Exec/);
  assert.match(persWorkspace.innerHTML, /zunsxl\/the-winds-of-murim/);

  // Clicking Persistence's Back to Standard button flips cleanly back
  const backBtn = persWorkspace.querySelector("#btn-v2-back-standard");
  assert.ok(backBtn, "Persistence toolbar renders quick return button");
  backBtn.click();
  await flush();

  assert.equal(shell.dataset.pipelineMode, "standard");
  assert.ok(btnStd.classList.contains("active"));
  assert.equal(storageStore.get("awm.pipelineMode"), "standard");
  assert.equal(historyCalls[historyCalls.length - 1], "/");
  assert.equal(windowObj.PersistencePipeline.isActive(), false);
});

test("Persistence Auto PR Watch checks [PERSISTENT] PRs, activates a matching PR, omits removed Stage 1 plan upload, and renders output tabs", async () => {
  const posted = [];
  let activePr = null;
  let orchState = {
    stage_id: "orchestrator",
    index: 1,
    name: "Orchestrator",
    status: "idle",
    verdict: "",
    attempt: 0,
    elapsed_seconds: 0,
    current_step: "",
    raw_log_tail: "",
    last_message: "",
    remediation_passes_used: 0,
    remediation_passes_by_stage: { "quality-gates": 0, "art-reviewer": 0, "code-review": 0 },
  };
  let openMatching = [
    {
      number: 99,
      title: "[PERSISTENT] Add caching layer",
      head_branch: "feat/cache",
      base_branch: "main",
      head_sha: "abc1234",
      url: "https://github.com/zunsxl/the-winds-of-murim/pull/99",
      is_draft: false,
      watch_status: "queued",
    },
  ];

  const makePayload = () => ({
    pipeline: {
      id: "persistence",
      name: "Persistence",
      stages: [
        { id: "orchestrator", index: 1, name: "Orchestrator", short_name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", kind: "orchestrator", status: orchState.status, verdict: orchState.verdict },
        { id: "quality-gates", index: 2, name: "Deterministic Quality Gates", short_name: "Quality Gates", skill: "quality-gates/run_gates.py", kind: "gates", status: "idle", verdict: "" },
        { id: "art-reviewer", index: 3, name: "Art Reviewer", short_name: "Art Reviewer", skill: "pi-profile art-reviewer", kind: "review", status: "idle", verdict: "" },
        { id: "code-review", index: 4, name: "Code Review", short_name: "Code Review", skill: "pi-profile code-reviewer", kind: "review", status: "idle", verdict: "" },
        { id: "release", index: 5, name: "Release", short_name: "Release", skill: "Merge PR, Build & GitHub Release", kind: "release", status: "idle", verdict: "" },
      ],
    },
    project: {
      id: "the-winds-of-murim",
      name: "zunsxl/the-winds-of-murim",
      path: "/home/andylam/Projects/the-winds-of-murim",
      local_cloned: true,
    },
    config: {
      thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
      default_thinking: "persistent",
      default_threads: 6,
      min_threads: 1,
      max_threads: 16,
      model: "gpt-6.3-astra",
      pr_title_marker: "[PERSISTENT]",
      pr_poll_interval_seconds: 30,
      skill_available: true,
    },
    settings: { stage_remediation_passes: { "quality-gates": 2, "art-reviewer": 2, "code-review": 2 } },
    active_pr: activePr,
    pr_watch: {
      enabled: true,
      title_marker: "[PERSISTENT]",
      poll_interval_seconds: 30,
      last_checked_utc: "2026-12-16T18:00:00Z",
      last_error: "",
      open_matching_prs: openMatching,
      processed_prs: {},
    },
    stages: {
      orchestrator: orchState,
      "quality-gates": { stage_id: "quality-gates", index: 2, name: "Deterministic Quality Gates", status: "idle", verdict: "" },
      "art-reviewer": { stage_id: "art-reviewer", index: 3, name: "Art Reviewer", status: "idle", verdict: "" },
      "code-review": { stage_id: "code-review", index: 4, name: "Code Review", status: "idle", verdict: "" },
      release: { stage_id: "release", index: 5, name: "Release", status: "idle", verdict: "" },
    },
    remediations: [],
    runs: [],
  });

  const { doc, flush } = createMockRuntime(
    {},
    async ({ url, body, opts }) => {
      if (url.startsWith("/api/persistence/state")) {
        return { ok: true, status: 200, json: async () => makePayload() };
      }
      if (url === "/api/persistence/pr-watch/poll") {
        posted.push({ url, body, csrf: opts.headers && opts.headers["X-CSRF-Token"] });
        activePr = {
          number: 99,
          title: "[PERSISTENT] Add caching layer",
          head_branch: "feat/cache",
          base_branch: "main",
          head_sha: "abc1234",
          url: "https://github.com/zunsxl/the-winds-of-murim/pull/99",
        };
        openMatching = [{ ...openMatching[0], watch_status: "processed", processed_status: "completed" }];
        orchState = {
          ...orchState,
          status: "completed",
          verdict: "PASS",
          attempt: 1,
          elapsed_seconds: 42,
          raw_log_tail: "Orchestrator started for PR #99...",
          last_message: "All verification stages passed and Release completed.",
        };
        return { ok: true, status: 200, json: async () => ({ ok: true, poll: { activated_pr: activePr, open_matching_prs: openMatching }, state: makePayload() }) };
      }
      if (url === "/api/persistence/pr-watch/activate") {
        posted.push({ url, body });
        return { ok: true, status: 200, json: async () => ({ ok: true, activated_pr: activePr, state: makePayload() }) };
      }
      if (url === "/api/persistence/stage/action") {
        posted.push({ url, body });
        if (body.action === "reset") {
          orchState = { ...orchState, status: "idle", verdict: "", attempt: 0, raw_log_tail: "", last_message: "" };
        }
        return { ok: true, status: 200, json: async () => ({ ok: true, state: makePayload() }) };
      }
      return undefined;
    },
    { search: "?pipeline=persistence" }
  );
  await flush();

  const ws = doc.getElementById("persistence-workspace");
  assert.equal(doc.getElementById("pers-plan-file"), null, "Removed Stage 1 plan.md upload must not render");
  assert.equal(doc.getElementById("pers-threads"), null, "Removed Stage 1 thread count must not render");
  assert.equal(ws.querySelector('[data-stage-select="codex-persistent-exec"]'), null, "Removed Stage 1 node must not render");
  assert.ok(doc.getElementById("pers-pr-watch-bar"), "Auto PR Watch bar renders");
  assert.ok(doc.getElementById("btn-pers-check-prs"), "Check PRs Now button renders");
  assert.match(ws.innerHTML, /\[PERSISTENT\]/);
  assert.match(ws.innerHTML, /#99/);

  // Click Check PRs Now -> posts to /api/persistence/pr-watch/poll with CSRF
  doc.getElementById("btn-pers-check-prs").click();
  await flush();

  assert.equal(posted[0].url, "/api/persistence/pr-watch/poll");
  assert.equal(posted[0].csrf, "test-csrf-token");
  assert.deepEqual(posted[0].body, { project: "the-winds-of-murim", auto_activate: true });

  const wsHtml = ws.innerHTML;
  assert.match(wsHtml, /Passed/);
  assert.match(wsHtml, /Grabbed PR #99/);
  assert.match(wsHtml, /feat\/cache → main/);
  assert.match(wsHtml, /https:\/\/github\.com\/zunsxl\/the-winds-of-murim\/pull\/99/);
  assert.match(wsHtml, /Orchestrator started for PR #99/);

  // Manual Activate button posts /api/persistence/pr-watch/activate
  const activateBtn = ws.querySelector('[data-pr-activate="99"]');
  assert.ok(activateBtn, "Matching PR row renders manual Activate button");
  activateBtn.click();
  await flush();
  assert.deepEqual(posted[1], {
    url: "/api/persistence/pr-watch/activate",
    body: { project: "the-winds-of-murim", pr_number: 99, force: true },
  });

  // Switch output tab to Final Report
  doc.querySelector('[data-pers-tab="report"]').click();
  await flush();
  assert.match(doc.getElementById("pers-output-body").innerHTML, /All verification stages passed/);

  // Reset returns Stage 1 Orchestrator to idle
  doc.getElementById("btn-pers-stage-reset").click();
  await flush();
  assert.equal(posted[2].url, "/api/persistence/stage/action");
  assert.equal(posted[2].body.stage_id, "orchestrator");
  assert.equal(posted[2].body.action, "reset");
  assert.match(doc.getElementById("pers-stage1-head-status").innerHTML, /Idle/);
});

test("Pipeline mode boots directly into Persistence from URL query param (?pipeline=persistence or legacy ?pipeline=v2) or localStorage", async () => {
  const fromQuery = createMockRuntime({}, null, { search: "?pipeline=persistence" });
  await fromQuery.flush();
  assert.equal(fromQuery.doc.querySelector(".app-shell").dataset.pipelineMode, "persistence");
  assert.equal(fromQuery.windowObj.PersistencePipeline.isActive(), true);
  assert.match(fromQuery.doc.getElementById("persistence-workspace").innerHTML, /STAGE 1 · PERSISTENCE ORCHESTRATOR/);
  assert.equal(
    fromQuery.apiCalls.some((c) => c.url.startsWith("/api/github/prs")),
    false,
    "skips Standard GitHub PR polling when booting into Persistence"
  );

  const fromLegacyQuery = createMockRuntime({}, null, { search: "?pipeline=v2" });
  await fromLegacyQuery.flush();
  assert.equal(fromLegacyQuery.doc.querySelector(".app-shell").dataset.pipelineMode, "persistence");

  const fromStorage = createMockRuntime({}, null, { localStorage: { "awm.pipelineMode": "persistence" } });
  await fromStorage.flush();
  assert.equal(fromStorage.doc.querySelector(".app-shell").dataset.pipelineMode, "persistence");
  assert.equal(fromStorage.windowObj.PersistencePipeline.isActive(), true);
});

test("Persistence pipeline loads cleanly when a repo has zero open PRs and never blocks on /api/state or /api/github/prs", async () => {
  const { doc, apiCalls, flush } = createMockRuntime(
    {
      project: {
        id: "no-pr-repo",
        name: "no-pr-repo",
        display_name: "zunsxl/no-pr-repo",
        path: "/tmp/no-pr-repo",
        orch_dir: "/tmp/no-pr-repo/.orchestrator",
        version: "",
        versions: [],
        version_source: "github",
        version_meta: {},
        local_cloned: true,
      },
      projects: [
        {
          id: "no-pr-repo",
          name: "no-pr-repo",
          display_name: "zunsxl/no-pr-repo",
          path: "/tmp/no-pr-repo",
          active_count: 0,
          watchdog_healthy: false,
          local_cloned: true,
        },
      ],
      nodes: [],
      edges: [],
    },
    async ({ url }) => {
      if (url.startsWith("/api/persistence/state")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            pipeline: {
              id: "persistence",
              name: "Persistence",
              stages: [{ id: "orchestrator", index: 1, name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", status: "idle" }],
            },
            project: {
              id: "no-pr-repo",
              name: "zunsxl/no-pr-repo",
              path: "/tmp/no-pr-repo",
              local_cloned: true,
            },
            config: {
              thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
              default_thinking: "persistent",
              model: "gpt-6.3-astra",
              pr_title_marker: "[PERSISTENT]",
              pr_poll_interval_seconds: 30,
              skill_available: true,
            },
            active_pr: null,
            pr_watch: { enabled: true, title_marker: "[PERSISTENT]", poll_interval_seconds: 30, open_matching_prs: [], processed_prs: {} },
            stages: {
              orchestrator: { stage_id: "orchestrator", index: 1, name: "Orchestrator", status: "idle", verdict: "", raw_log_tail: "", last_message: "" },
            },
            remediations: [],
            runs: [],
          }),
        };
      }
      return undefined;
    },
    { search: "?pipeline=persistence" }
  );
  await flush();

  assert.equal(apiCalls.some((c) => c.url.startsWith("/api/state")), false, "Persistence boot does not wait on Standard /api/state");
  assert.equal(apiCalls.some((c) => c.url.startsWith("/api/github/prs")), false, "Persistence boot does not require GitHub PR polling");
  assert.equal(apiCalls.some((c) => c.url.startsWith("/api/persistence/state")), true, "Persistence boot loads /api/persistence/state");
  assert.match(doc.getElementById("project-subtitle").textContent, /Persistence Pipeline/);
  assert.doesNotMatch(doc.getElementById("project-subtitle").textContent, /No open PRs/);
  assert.ok(doc.getElementById("pers-pr-watch-bar"), "Auto PR Watch bar is rendered and ready");
  assert.ok(doc.getElementById("btn-pers-stage-start") && doc.getElementById("btn-pers-stage-stop") && doc.getElementById("btn-pers-stage-resume"));
});

test("Persistence renders all 5 stages (Orchestrator, Quality Gates, Art Reviewer, Code Review, Release) and spawns Remediation on issues", async () => {
  const actions = [];
  const makeMultiStageState = (rems = []) => ({
    pipeline: {
      id: "persistence",
      name: "Persistence",
      stages: [
        { id: "orchestrator", index: 1, name: "Orchestrator", short_name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", kind: "orchestrator", status: "idle", verdict: "" },
        { id: "quality-gates", index: 2, name: "Deterministic Quality Gates", short_name: "Quality Gates", skill: "quality-gates/run_gates.py", kind: "gates", status: "completed", verdict: "PASS" },
        { id: "art-reviewer", index: 3, name: "Art Reviewer", short_name: "Art Reviewer", skill: "pi-profile art-reviewer", kind: "review", status: "completed", verdict: "PASS" },
        { id: "code-review", index: 4, name: "Code Review", short_name: "Code Review", skill: "pi-profile code-reviewer", kind: "review", status: "failed", verdict: "FAIL" },
        { id: "release", index: 5, name: "Release", short_name: "Release", skill: "Merge PR, Build & GitHub Release", kind: "release", status: "idle", verdict: "" },
      ],
    },
    project: { id: "demo", name: "zunsxl/demo", path: "/tmp/demo", local_cloned: true },
    config: {
      thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
      default_thinking: "persistent",
      default_threads: 6,
      min_threads: 1,
      max_threads: 16,
      model: "gpt-6.3-astra",
      sandbox: "danger-full-access",
      skill_available: true,
    },
    settings: { stage_remediation_passes: { "quality-gates": 2, "art-reviewer": 1, "code-review": 3 } },
    active_pr: { number: 12, title: "[PERSISTENT] Fix parser", head_branch: "fix/parser", base_branch: "main", url: "https://github.com/zunsxl/demo/pull/12" },
    pr_watch: { enabled: true, title_marker: "[PERSISTENT]", poll_interval_seconds: 30, open_matching_prs: [], processed_prs: {} },
    stages: {
      orchestrator: { stage_id: "orchestrator", index: 1, name: "Orchestrator", status: "idle", verdict: "", remediation_passes_used: 0 },
      "quality-gates": { stage_id: "quality-gates", index: 2, name: "Deterministic Quality Gates", status: "completed", verdict: "PASS", command_label: "quality-gates/run_gates.py" },
      "art-reviewer": { stage_id: "art-reviewer", index: 3, name: "Art Reviewer", status: "completed", verdict: "PASS", provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      "code-review": { stage_id: "code-review", index: 4, name: "Code Review", status: "failed", verdict: "FAIL", provider: "antigravity", model: "gemini-4-neon", thinking: "high", findings_summary: "Null deref in parser.py" },
      release: { stage_id: "release", index: 5, name: "Release", status: "idle", verdict: "", provider: "antigravity", model: "gemini-4-neon", thinking: "high", release_tag: "v0.2.2", release_url: "https://github.com/zunsxl/demo/releases/tag/v0.2.2" },
    },
    remediations: rems,
    runs: [],
  });

  let currentRems = [];
  const { doc, flush } = createMockRuntime(
    {},
    async ({ url, body }) => {
      if (url.startsWith("/api/persistence/state")) {
        return { ok: true, status: 200, json: async () => makeMultiStageState(currentRems) };
      }
      if (url === "/api/persistence/stage/override") {
        actions.push({ url, body });
        return { ok: true, status: 200, json: async () => ({ ok: true, state: makeMultiStageState(currentRems) }) };
      }
      if (url === "/api/persistence/settings") {
        actions.push({ url, body });
        return { ok: true, status: 200, json: async () => ({ ok: true, state: makeMultiStageState(currentRems) }) };
      }
      if (url === "/api/persistence/stage/action") {
        actions.push({ url, body });
        return { ok: true, status: 200, json: async () => ({ ok: true, state: makeMultiStageState(currentRems) }) };
      }
      if (url === "/api/persistence/remediate") {
        actions.push({ url, body });
        currentRems = [
          {
            id: "REM-1",
            source_stage: body.source_stage,
            pass_number: 1,
            status: "completed",
            sandbox: "danger-full-access",
            commit_sha: "abc1234",
            pushed: true,
            raw_log_tail: "Fixed null deref cleanly.",
          },
        ];
        return { ok: true, status: 200, json: async () => ({ ok: true, state: makeMultiStageState(currentRems) }) };
      }
      return undefined;
    },
    { search: "?pipeline=persistence" }
  );
  await flush();

  const ws = doc.getElementById("persistence-workspace");
  assert.doesNotMatch(ws.innerHTML, /danger-full-access/, "Persistence UI omits --sandbox danger-full-access visual");
  assert.equal(ws.querySelector('[data-stage-select="codex-persistent-exec"]'), null, "Removed Codex Exec stage must not render");
  for (const sid of ["orchestrator", "quality-gates", "art-reviewer", "code-review", "release"]) {
    assert.ok(ws.querySelector(`[data-stage-select="${sid}"]`), `Expected stage node ${sid} on Persistence track`);
  }

  // Stage 1 Orchestrator -> deterministic supervision (NO model picker, NO remediation selector)
  ws.querySelector('[data-stage-select="orchestrator"]').click();
  await flush();
  assert.equal(doc.getElementById("pers-auto-orchestrate"), null, "Orchestrator must omit auto-handoff toggle");
  assert.equal(doc.getElementById("pers-max-rem"), null, "Orchestrator must omit remediation count selector");
  assert.equal(doc.getElementById("pers-stage-rem-passes"), null, "Orchestrator must not render per-stage remediation selector");
  assert.equal(ws.querySelector('[data-stage-model-picker="orchestrator"]'), null, "Stage 1 Orchestrator omits dead model picker");
  assert.ok(
    doc.getElementById("btn-pers-stage-start") &&
      doc.getElementById("btn-pers-stage-stop") &&
      doc.getElementById("btn-pers-stage-resume"),
    "Stage 1 Orchestrator renders Start, Stop, and Resume"
  );
  doc.getElementById("btn-pers-stage-start").click();
  await flush();
  assert.equal(actions[0].url, "/api/persistence/stage/action");
  assert.equal(actions[0].body.project, "demo");
  assert.equal(actions[0].body.stage_id, "orchestrator");
  assert.equal(actions[0].body.action, "start");
  assert.equal(actions[0].body.provider, undefined, "Stage 1 Orchestrator start must not send bogus model override");

  // Verify Stages 2, 3, 4 all render Start / Stop / Resume + Provider / Model / Thinking + individual Remediation Passes selector
  for (const [sid, expectedRem] of [
    ["quality-gates", "2"],
    ["art-reviewer", "1"],
    ["code-review", "3"],
  ]) {
    ws.querySelector(`[data-stage-select="${sid}"]`).click();
    await flush();
    assert.ok(
      doc.getElementById("btn-pers-stage-start") &&
        doc.getElementById("btn-pers-stage-stop") &&
        doc.getElementById("btn-pers-stage-resume"),
      `Stage ${sid} must render Start, Stop, and Resume`
    );
    const remSel = doc.getElementById("pers-stage-rem-passes");
    assert.ok(remSel, `Stage ${sid} must render its own Remediation Passes selector`);
    assert.equal(remSel.value, expectedRem);
  }

  // On failed Code Review stage -> update its remediation pass count, save model override, test Resume, and spawn Remediation
  const crRemSel = doc.getElementById("pers-stage-rem-passes");
  crRemSel.value = "4";
  crRemSel.dispatchEvent({ type: "change" });
  await flush();
  assert.deepEqual(actions[1], {
    url: "/api/persistence/settings",
    body: { project: "demo", stage_id: "code-review", remediation_passes: 4 },
  });

  const crPicker = ws.querySelector('[data-stage-model-picker="code-review"]');
  assert.ok(crPicker.querySelector(".pers-sel-provider") && crPicker.querySelector(".pers-sel-model") && crPicker.querySelector(".pers-sel-thinking"));
  const crThink = crPicker.querySelector(".pers-sel-thinking");
  crThink.value = "medium";
  crThink.dispatchEvent({ type: "change" });
  await flush();
  assert.equal(actions[2].url, "/api/persistence/stage/override");
  assert.equal(actions[2].body.stage_id, "code-review");
  assert.equal(actions[2].body.thinking, "medium");

  doc.getElementById("btn-pers-stage-resume").click();
  await flush();
  assert.equal(actions[3].url, "/api/persistence/stage/action");
  assert.equal(actions[3].body.stage_id, "code-review");
  assert.equal(actions[3].body.action, "resume");

  doc.getElementById("btn-pers-remediate").click();
  await flush();
  assert.deepEqual(actions[4], {
    url: "/api/persistence/remediate",
    body: { project: "demo", source_stage: "code-review" },
  });
  assert.match(ws.innerHTML, /REM-1/);
  assert.match(ws.innerHTML, /Fixed null deref cleanly\./);

  // Inspect Stage 5 Release: shows prerequisite pills, Provider/Model/Thinking, Start/Stop/Resume, disabled Start while Code Review failed, and release URL banner
  ws.querySelector('[data-stage-select="release"]').click();
  await flush();
  assert.ok(ws.querySelector('[data-stage-model-picker="release"]'), "Stage 5 Release renders Provider/Model/Thinking picker");
  assert.ok(
    doc.getElementById("btn-pers-stage-start") &&
      doc.getElementById("btn-pers-stage-stop") &&
      doc.getElementById("btn-pers-stage-resume"),
    "Stage 5 Release renders Start, Stop, and Resume"
  );
  assert.equal(doc.getElementById("btn-pers-stage-start").disabled, true, "Release Start disabled until Code Review passes");
  assert.match(ws.innerHTML, /GitHub Release Published/);
  assert.match(ws.innerHTML, /https:\/\/github\.com\/zunsxl\/demo\/releases\/tag\/v0\.2\.2/);
});

test("Default Models drawer isolates Standard and Persistence roles, fetches, and saves per active pipeline", async () => {
  const savedPosts = [];
  const { doc, apiCalls, flush } = createMockRuntime(
    {},
    async ({ url, method, body }) => {
      if (url.startsWith("/api/models") && url.includes("pipeline=persistence")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            pipeline: "persistence",
            providers: {
              "openai-codex": ["gpt-6.3-astra", "gpt-5.4"],
              antigravity: ["gemini-4-neon"],
              "google-ai-ultra": ["gemini-2.5-pro"],
            },
            model_thinking_levels: {
              "openai-codex/gpt-6.3-astra": ["low", "medium", "high", "xhigh", "persistent"],
              "openai-codex/gpt-5.4": ["low", "medium", "high", "xhigh", "persistent"],
              "antigravity/gemini-4-neon": ["low", "medium", "high", "xhigh"],
              "google-ai-ultra/gemini-2.5-pro": ["low", "medium", "high"],
            },
            thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
            defaults: {
              "codex-persistent-exec": { provider: "openai-codex", model: "gpt-6.3-astra", thinking: "persistent" },
              remediation: { provider: "openai-codex", model: "gpt-6.3-astra", thinking: "persistent" },
              orchestrator: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
              "art-reviewer": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
              "code-reviewer": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
              release: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
            },
            saved_defaults: {},
            defaults_path: "~/.config/agent-workflow-monitor/persistence-default-models.json",
          }),
        };
      }
      if (url === "/api/defaults/models" && method === "POST") {
        savedPosts.push(body);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            pipeline: body.pipeline,
            defaults: body.roles || {},
            saved_defaults: body.reset ? {} : body.roles || {},
            defaults_path:
              body.pipeline === "persistence"
                ? "~/.config/agent-workflow-monitor/persistence-default-models.json"
                : "~/.config/agent-workflow-monitor/default-models.json",
          }),
        };
      }
      return undefined;
    }
  );
  await flush();

  // Open Default Models in Standard mode -> shows 11 Standard LLM roles (incl. Orchestrator Bounded Escalation) and saves with pipeline="standard"
  doc.getElementById("btn-default-models").click();
  await flush();
  const body = doc.getElementById("defaults-drawer-body");
  assert.equal(body.querySelectorAll(".defaults-role-row").length, 11);
  assert.ok(body.querySelector('[data-default-role="product-manager"]'));
  assert.ok(body.querySelector('[data-default-role="orchestrator"]'));
  assert.equal(body.querySelector('[data-default-role="overseer"]'), null);
  assert.equal(body.querySelector('[data-default-role="overseer-remediator"]'), null);
  assert.equal(body.querySelector('[data-default-role="codex-persistent-exec"]'), null);

  doc.getElementById("btn-defaults-save").click();
  await flush();
  assert.equal(savedPosts[0].pipeline, "standard");
  assert.ok("product-manager" in savedPosts[0].roles);
  assert.ok(!("codex-persistent-exec" in savedPosts[0].roles));

  // Flip to Persistence while drawer is open -> drawer switches to 4 real LLM Persistence roles & fetches pipeline=persistence
  doc.querySelector('#pipeline-mode-switch [data-pipeline-mode="persistence"]').click();
  await flush();
  assert.ok(apiCalls.some((c) => c.url.includes("/api/models") && c.url.includes("pipeline=persistence")));
  assert.equal(body.querySelectorAll(".defaults-role-row").length, 4);
  assert.equal(body.querySelector('[data-default-role="codex-persistent-exec"]'), null);
  assert.equal(body.querySelector('[data-default-role="orchestrator"]'), null);
  assert.ok(body.querySelector('[data-default-role="remediation"]'));
  assert.ok(body.querySelector('[data-default-role="art-reviewer"]'));
  assert.ok(body.querySelector('[data-default-role="code-reviewer"]'));
  assert.ok(body.querySelector('[data-default-role="release"]'));
  assert.equal(body.querySelector('[data-default-role="product-manager"]'), null);

  // Change Persistence code-reviewer and save -> posts pipeline="persistence" only
  const crProv = body.querySelector('[data-default-role="code-reviewer"] .def-sel-provider');
  crProv.value = "google-ai-ultra";
  crProv.dispatchEvent({ type: "change" });
  await flush();
  doc.getElementById("btn-defaults-save").click();
  await flush();

  assert.equal(savedPosts[1].pipeline, "persistence");
  assert.equal(savedPosts[1].roles["code-reviewer"].provider, "google-ai-ultra");
  assert.equal(savedPosts[1].roles["code-reviewer"].model, "gemini-2.5-pro");
  assert.ok("remediation" in savedPosts[1].roles);
  assert.ok(!("codex-persistent-exec" in savedPosts[1].roles));
  assert.ok(!("orchestrator" in savedPosts[1].roles));
  assert.ok(!("product-manager" in savedPosts[1].roles));
});

test("Persistence UI supports model Reset button, SKIP badge/prereqs, non-Codex remediation without skill, lazy polling, and in-place log patching", async () => {
  const actions = [];
  const stateUrls = [];
  let logTick = "line 1";
  let runningStage = "orchestrator";
  const makeState = () => ({
    pipeline: {
      id: "persistence",
      name: "Persistence",
      stages: [
        { id: "orchestrator", index: 1, name: "Orchestrator", short_name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", kind: "orchestrator", status: runningStage === "orchestrator" ? "running" : "completed", verdict: runningStage === "orchestrator" ? "" : "PASS" },
        { id: "quality-gates", index: 2, name: "Deterministic Quality Gates", short_name: "Quality Gates", skill: "run_gates.py", kind: "gates", status: "completed", verdict: "PASS" },
        { id: "art-reviewer", index: 3, name: "Art Reviewer", short_name: "Art Reviewer", skill: "pi-profile art-reviewer", kind: "review", status: "completed", verdict: "SKIP" },
        { id: "code-review", index: 4, name: "Code Review", short_name: "Code Review", skill: "pi-profile code-reviewer", kind: "review", status: runningStage === "code-review" ? "running" : "completed", verdict: runningStage === "code-review" ? "" : "PASS" },
        { id: "release", index: 5, name: "Release", short_name: "Release", skill: "Merge PR, Build & GitHub Release", kind: "release", status: "idle", verdict: "" },
      ],
    },
    project: { id: "demo", name: "demo", path: "/tmp/demo", local_cloned: true },
    config: {
      thinking_levels: ["low", "medium", "high", "xhigh", "persistent"],
      default_thinking: "persistent",
      default_threads: 6,
      min_threads: 1,
      max_threads: 16,
      model: "gpt-6.3-astra",
      skill_available: false, // Codex skill NOT installed
      role_models: {
        remediation: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
        "art-reviewer": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
        "code-reviewer": { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
        release: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
      },
    },
    settings: { stage_remediation_passes: { "quality-gates": 2, "art-reviewer": 1, "code-review": 2 } },
    stage_overrides: {
      "code-review": { provider: "openai-codex", model: "gpt-5.4", thinking: "medium" },
    },
    active_pr: { number: 7, title: "[PERSISTENT] Test", head_branch: "feat/test", base_branch: "main" },
    pr_watch: { enabled: true, title_marker: "[PERSISTENT]", poll_interval_seconds: 30, open_matching_prs: [], processed_prs: {} },
    stages: {
      orchestrator: {
        stage_id: "orchestrator",
        index: 1,
        name: "Orchestrator",
        status: runningStage === "orchestrator" ? "running" : "completed",
        verdict: runningStage === "orchestrator" ? "" : "PASS",
        raw_log_tail: logTick,
      },
      "quality-gates": { stage_id: "quality-gates", index: 2, name: "Deterministic Quality Gates", status: "completed", verdict: "PASS", remediation_passes_limit: 2 },
      "art-reviewer": { stage_id: "art-reviewer", index: 3, name: "Art Reviewer", status: "completed", verdict: "SKIP", remediation_passes_limit: 1 },
      "code-review": {
        stage_id: "code-review",
        index: 4,
        name: "Code Review",
        status: runningStage === "code-review" ? "running" : "completed",
        verdict: runningStage === "code-review" ? "" : "PASS",
        model_source: "custom",
        provider: "openai-codex",
        model: "gpt-5.4",
        thinking: "medium",
        remediation_passes_limit: 2,
      },
      release: { stage_id: "release", index: 5, name: "Release", status: "idle", verdict: "" },
    },
    remediations: [],
    runs: [],
  });

  const { doc, windowObj, flush } = createMockRuntime(
    {},
    async ({ url, method, body }) => {
      if (url.startsWith("/api/persistence/state")) {
        stateUrls.push(url);
        return { ok: true, status: 200, json: async () => makeState() };
      }
      if (url === "/api/persistence/stage/override" && method === "POST") {
        actions.push({ url, body });
        const next = makeState();
        if (body.clear) {
          delete next.stage_overrides[body.stage_id];
          next.stages[body.stage_id].model_source = "default";
        }
        return { ok: true, status: 200, json: async () => ({ ok: true, state: next }) };
      }
      return undefined;
    },
    { search: "?pipeline=persistence&project=demo" }
  );
  await flush();

  const ws = doc.getElementById("persistence-workspace");
  // Lazy hydration query includes stage=orchestrator
  assert.ok(stateUrls.some((u) => u.includes("stage=orchestrator")), "State fetch passes selected stage for lazy hydration");

  // Stage 1 Orchestrator in-place log patch preserves DOM node identity during background poll
  const logNodeBefore = doc.getElementById("pers-output-log");
  assert.equal(logNodeBefore.textContent, "line 1");
  logTick = "line 1\nline 2";
  windowObj.PersistencePipeline.poll();
  await flush();
  const logNodeAfter = doc.getElementById("pers-output-log");
  assert.strictEqual(logNodeAfter, logNodeBefore, "Background poll patches #pers-output-log in place without destroying DOM");
  assert.equal(logNodeAfter.textContent, "line 1\nline 2");

  // Plan tab is removed
  assert.equal(ws.querySelector('[data-pers-tab="plan"]'), null);

  // Art Reviewer displays "Skipped" badge for VERDICT: SKIP
  assert.equal(ws.querySelector('[data-track-status="art-reviewer"]').textContent, "Skipped");

  // Follow Active automatically switches to code-review when it becomes the running stage on poll
  runningStage = "code-review";
  windowObj.PersistencePipeline.poll();
  await flush();
  assert.ok(ws.querySelector('[data-stage-model-picker="code-review"]'), "Follow Active auto-switches to running code-review stage");

  // Finish running stages -> non-Codex remediation button enabled even with skill_available=false, and Reset override clears Custom
  runningStage = "";
  windowObj.PersistencePipeline.poll();
  await flush();
  const remBtn = doc.getElementById("btn-pers-remediate");
  assert.equal(remBtn.disabled, false, "Non-Codex remediation must stay enabled when Codex skill_available is false");

  const resetOvBtn = ws.querySelector('[data-stage-model-reset="code-review"]');
  assert.ok(resetOvBtn, "Custom model override shows Reset button");
  resetOvBtn.click();
  await flush();
  assert.deepEqual(actions[0], {
    url: "/api/persistence/stage/override",
    body: { project: "demo", stage_id: "code-review", clear: true },
  });

  // Stage 5 Release Start is ENABLED when Quality Gates=PASS, Art Reviewer=SKIP, Code Review=PASS
  ws.querySelector('[data-stage-select="release"]').click();
  await flush();
  assert.equal(doc.getElementById("btn-pers-stage-start").disabled, false, "Art Reviewer SKIP satisfies Release prerequisites");
});

test("Milestone 3: index.html uses local vendored /vendor/three/ importmap (no CDN) and office3d.js defines pause/resume/dispose", () => {
  const importMapMatch = INDEX_HTML.match(/<script\s+type="importmap">([\s\S]*?)<\/script>/i);
  assert.ok(importMapMatch, "index.html must include an importmap script");
  const importMap = JSON.parse(importMapMatch[1]);
  assert.equal(importMap.imports.three, "/vendor/three/three.module.js");
  assert.equal(importMap.imports["three/addons/controls/OrbitControls.js"], "/vendor/three/OrbitControls.js");
  assert.doesNotMatch(INDEX_HTML, /cdn\.jsdelivr\.net/i, "index.html must not reference cdn.jsdelivr.net");

  assert.match(OFFICE3D_JS, /\bpause\s*\(\s*\)\s*\{/, "office3d.js must define pause()");
  assert.match(OFFICE3D_JS, /\bresume\s*\(\s*\)\s*\{/, "office3d.js must define resume()");
  assert.match(OFFICE3D_JS, /\bdispose\s*\(\s*\)\s*\{/, "office3d.js must define dispose()");
});

test("Milestone 3: javascript: PR URLs in Standard PR launch bar and Plan drawer are neutralized", async () => {
  const { doc, flush } = createMockRuntime({}, async ({ url }) => {
    if (url.startsWith("/api/github/prs")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          repo: "zunsxl/the-winds-of-murim",
          checked_utc: "2026-12-13T00:55:00Z",
          prs: [
            {
              number: 19,
              title: "v0.2.0: Malicious Link Test",
              branch: "v0.2.0-spec",
              version: "v0.2.0",
              url: "javascript:alert(1)",
              head_sha: "abc123",
              pipeline_status: "idle",
              spec_overrides: {},
              has_product_spec: true,
            },
          ],
        }),
      };
    }
    if (url.startsWith("/api/plan/status")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          project: "the-winds-of-murim",
          available: true,
          suggested_version: "v0.3.0",
          defaults: { provider: "antigravity", model: "gemini-4-neon", thinking: "high" },
          busy: false,
          run: {
            id: "plan-run-1",
            status: "completed",
            version: "v0.3.0",
            filename: "plan.md",
            pr_number: 42,
            pr_url: "javascript:alert(2)",
            log_tail: "Completed plan run.",
          },
        }),
      };
    }
    return undefined;
  });
  await flush();

  const prBar = doc.getElementById("pr-launch-bar");
  assert.match(prBar.textContent, /PR #19: v0\.2\.0: Malicious Link Test/);
  assert.equal(prBar.querySelectorAll("a").length, 0, "javascript: PR URL must not render an anchor tag in PR launch bar");
  assert.doesNotMatch(prBar.innerHTML, /href\s*=\s*["']\s*javascript:/i);

  doc.getElementById("btn-upload-plan").click();
  await flush();
  const planStatus = doc.getElementById("plan-run-status");
  assert.match(planStatus.textContent, /Completed plan run\./);
  assert.equal(planStatus.querySelectorAll("a").length, 0, "javascript: PR URL must not render an anchor tag in Plan drawer");
  assert.doesNotMatch(planStatus.innerHTML, /href\s*=\s*["']\s*javascript:/i);
});

test("Milestone 3: 304 Not Modified responses from /api/state and /api/persistence/state preserve rendered state cleanly", async () => {
  // 1. Standard pipeline /api/state -> 200 with ETag on boot, then background poll -> 304 Not Modified
  let stdExpect304 = false;
  let std304Count = 0;
  let stdIfNoneMatch = "";
  const stdRuntime = createMockRuntime({}, async ({ url, opts, baseState }) => {
    if (url.startsWith("/api/state")) {
      if (!stdExpect304) {
        return {
          ok: true,
          status: 200,
          headers: new Map([["etag", 'W/"std-etag-1"']]),
          json: async () => baseState(),
        };
      }
      std304Count++;
      stdIfNoneMatch = (opts.headers && opts.headers["If-None-Match"]) || "";
      return {
        ok: false,
        status: 304,
        json: async () => {
          throw new Error("304 response body must not be parsed");
        },
      };
    }
    return undefined;
  });
  await stdRuntime.flush();

  const htmlBefore = stdRuntime.doc.getElementById("dag-columns").innerHTML;
  const summaryBefore = stdRuntime.doc.getElementById("summary-pills").innerHTML;
  assert.match(htmlBefore, /PRODUCT-MANAGER/);
  assert.match(htmlBefore, /ARCH-001/);

  stdExpect304 = true;
  const poll3s = stdRuntime.intervals.find((i) => i.ms === 3000);
  assert.ok(poll3s, "Standard pipeline registers a 3000ms background poll interval");
  poll3s.fn();
  await stdRuntime.flush();

  assert.equal(std304Count, 1);
  assert.equal(stdIfNoneMatch, 'W/"std-etag-1"');
  assert.equal(stdRuntime.doc.getElementById("dag-columns").innerHTML, htmlBefore);
  assert.equal(stdRuntime.doc.getElementById("summary-pills").innerHTML, summaryBefore);

  // 2. Persistence pipeline /api/persistence/state -> 200 with ETag on boot, then poll -> 304 Not Modified
  let persExpect304 = false;
  let pers304Count = 0;
  let persIfNoneMatch = "";
  const persRuntime = createMockRuntime(
    {},
    async ({ url, opts }) => {
      if (url.startsWith("/api/persistence/state")) {
        if (!persExpect304) {
          return {
            ok: true,
            status: 200,
            headers: new Map([["etag", 'W/"pers-etag-1"']]),
            json: async () => ({
              pipeline: {
                id: "persistence",
                name: "Persistence",
                stages: [
                  { id: "orchestrator", index: 1, name: "Orchestrator", short_name: "Orchestrator", skill: "Auto-activates on [PERSISTENT] PRs", kind: "orchestrator", status: "running", verdict: "" },
                ],
              },
              project: { id: "the-winds-of-murim", name: "the-winds-of-murim", path: "/tmp/demo", local_cloned: true },
              config: { thinking_levels: ["high", "persistent"], default_thinking: "persistent", skill_available: true },
              active_pr: { number: 77, title: "[PERSISTENT] Keep State on 304", head_branch: "feat/304", base_branch: "main" },
              pr_watch: { enabled: true, title_marker: "[PERSISTENT]", poll_interval_seconds: 30, open_matching_prs: [], processed_prs: {} },
              stages: {
                orchestrator: {
                  stage_id: "orchestrator",
                  index: 1,
                  name: "Orchestrator",
                  status: "running",
                  verdict: "",
                  raw_log_tail: "preserved log output",
                },
              },
              remediations: [],
              runs: [],
            }),
          };
        }
        pers304Count++;
        persIfNoneMatch = (opts.headers && opts.headers["If-None-Match"]) || "";
        return {
          ok: false,
          status: 304,
          json: async () => {
            throw new Error("304 response body must not be parsed");
          },
        };
      }
      return undefined;
    },
    { search: "?pipeline=persistence&project=the-winds-of-murim" }
  );
  await persRuntime.flush();

  const logBefore = persRuntime.doc.getElementById("pers-output-log");
  assert.ok(logBefore, "Persistence output log rendered before 304 poll");
  assert.equal(logBefore.textContent, "preserved log output");

  persExpect304 = true;
  persRuntime.windowObj.PersistencePipeline.poll();
  await persRuntime.flush();

  assert.equal(pers304Count, 1);
  assert.equal(persIfNoneMatch, 'W/"pers-etag-1"');
  const logAfter = persRuntime.doc.getElementById("pers-output-log");
  assert.strictEqual(logAfter, logBefore, "304 poll preserves #pers-output-log DOM node without re-render");
  assert.equal(logAfter.textContent, "preserved log output");
});
