(() => {
  "use strict";

  const API = "/api/model-center";
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  const safeUrl = (value) => {
    const raw = String(value || "");
    return /^https?:\/\//i.test(raw) ? raw : "";
  };
  const pct = (value) => `${Math.max(0, Math.min(100, Number(value) || 0)).toFixed(1)}%`;

  const ui = {
    state: null,
    view: "overview",
    settingsPopulated: false,
    quantChoice: {},
    notebookOpen: new Set(),
    notebookConfirm: new Set(),
    colabAuth: null,
    modalOpen: false,
    authTimer: null,
    authDone: false,
    loading: false,
  };

  let toastId = 0;

  function toast(message, kind = "info", timeout = 5200) {
    const node = document.createElement("div");
    node.className = `toast ${kind}`;
    node.textContent = String(message);
    $("#toast-stack").appendChild(node);
    const id = ++toastId;
    setTimeout(() => {
      if (node.parentNode) node.remove();
    }, timeout + (id % 3) * 300);
  }

  function token() {
    return localStorage.getItem("vortex.controlToken") || "";
  }

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), options.timeout || 30000);
    const headers = { "Accept": "application/json" };
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (token()) headers["X-Vortex-Token"] = token();
    try {
      const response = await fetch(API + path, {
        method: options.method || "GET",
        headers,
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
        signal: controller.signal,
      });
      const text = await response.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch (_) { data = { detail: text }; }
      if (!response.ok) {
        const detail = data && data.detail ? data.detail : `HTTP ${response.status}`;
        const error = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (err) {
      if (err.name === "AbortError") throw new Error("Сервер не ответил вовремя.");
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  function fmtBytes(bytes) {
    const value = Number(bytes) || 0;
    if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(2)} ГБ`;
    if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} МБ`;
    if (value >= 1024) return `${(value / 1024).toFixed(1)} КБ`;
    return `${value} Б`;
  }

  function fmtSpeed(bps) {
    const value = Number(bps) || 0;
    if (value <= 0) return "—";
    if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} МБ/с`;
    return `${(value / 1024).toFixed(1)} КБ/с`;
  }

  function fmtEta(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    const value = Math.max(0, Math.round(Number(seconds)));
    if (value < 60) return `${value} с`;
    if (value < 3600) return `${Math.floor(value / 60)} мин ${value % 60} с`;
    return `${Math.floor(value / 3600)} ч ${Math.floor((value % 3600) / 60)} мин`;
  }

  function fmtDate(ts) {
    if (!ts) return "—";
    try {
      return new Date(Number(ts) * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    } catch (_) { return "—"; }
  }

  function levelTag(level) {
    if (level === "ok" || level === "success") return "ok";
    if (level === "warning" || level === "warn") return "warn";
    if (level === "danger" || level === "error") return "err";
    return "";
  }

  function statusLabel(status) {
    const map = {
      ready: "Ready", running: "Running", installed: "Installed", downloaded: "Downloaded",
      stopped: "Stopped", error: "Error", unavailable: "Unavailable", testing: "Testing",
      completed: "Completed", failed: "Failed", paused: "Paused", downloading: "Downloading",
      verifying: "Verifying", cancelled: "Cancelled", pending: "Pending", active: "Active",
      needs_key: "Needs key", rate_limited: "Rate limited", cooldown: "Cooldown",
      created: "Created", unknown: "Unknown", analyzed: "Analyzed", timeout: "Timeout",
    };
    return map[status] || String(status || "—");
  }

  function statusDot(status) {
    if (["ready", "running", "completed", "active", "success"].includes(status)) return "ok";
    if (["error", "failed", "unavailable", "cancelled", "needs_key"].includes(status)) return "err";
    if (["paused", "cooldown", "rate_limited", "timeout", "testing", "downloading", "verifying"].includes(status)) return "warn";
    return "";
  }

  async function loadState(silent = true) {
    if (ui.loading) return;
    ui.loading = true;
    try {
      ui.state = await api("/state", { timeout: 45000 });
      render();
    } catch (err) {
      if (!silent || !ui.state) {
        toast(`Не удалось обновить состояние: ${err.message}`, "err", 8000);
        if (err.status === 401) openTokenHelp();
      }
    } finally {
      ui.loading = false;
    }
  }

  function render() {
    if (!ui.state) return;
    renderHeader();
    renderOverview();
    renderLocal();
    renderCloud();
    renderColab();
    renderNotebooks();
    renderDownloads();
    renderSessions();
    if (!ui.settingsPopulated) populateSettings();
    renderSettingsMeta();
  }

  function renderHeader() {
    const state = ui.state;
    const active = state.active_model || (state.registry && state.registry.summary && state.registry.summary.active_model) || null;
    renderModelPicker(active);
    const modelPill = $("#active-model-pill");
    modelPill.textContent = active ? `Model: ${active.name}` : "Model: —";
    modelPill.title = active ? `${active.source} · ${active.provider || ""} · ${active.status}` : "Модель не выбрана";
    modelPill.classList.toggle("ok", Boolean(active));
    const hw = state.hardware || {};
    const primary = (hw.gpus || [])[0];
    const hwText = primary && primary.name ? `${primary.name}${hw.gpu_total_vram_gb ? ` · ${hw.gpu_total_vram_gb} GB` : ""}` : (hw.cpu_model || "CPU");
    const hardwarePill = $("#hardware-pill");
    hardwarePill.textContent = `HW: ${hwText}`;
    hardwarePill.title = `${hw.os_label || ""} · RAM ${hw.ram_total_gb || 0} GB · ${hw.cpu_threads || 0} threads`;
    const errors = (state.events || []).filter((e) => e.level === "error").length;
    const notifications = $("#notifications-pill");
    notifications.textContent = `${errors ? "⚠" : "●"} ${errors}`;
    notifications.classList.toggle("err", errors > 0);
    const activeDownloads = (state.downloads || []).filter((d) => ["pending", "downloading", "verifying"].includes(d.status)).length;
    $("#downloads-badge").textContent = String(activeDownloads);
    $("#downloads-badge").classList.toggle("hot", activeDownloads > 0);
    const running = ((state.backends && state.backends.running) || []).length;
    const colabReady = ((state.colab && state.colab.sessions) || []).filter((s) => ["ready", "running", "active"].includes(s.status)).length;
    const sessionsBadge = running + colabReady;
    $("#sessions-badge").textContent = String(sessionsBadge);
    $("#sessions-badge").classList.toggle("hot", sessionsBadge > 0);
    $("#section-chip").textContent = viewTitle(ui.view).replace(/\s+\d+$/, "");
    const keyBackend = $("#key-backend-pill");
    if (keyBackend) keyBackend.textContent = `Key storage: ${state.settings_meta?.key_backend || "—"}`;
    $$(".nav-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.view === ui.view));
    $$(".view").forEach((section) => section.classList.toggle("active", section.id === `view-${ui.view}`));
    if (ui.authTimer) updateAuthModalFromState();
  }

  function renderModelPicker(active) {
    const select = $("#model-picker");
    if (!select) return;
    const models = (ui.state?.registry?.models || []);
    const signature = models.map((m) => `${m.id}:${m.status}:${m.name}`).join("|") + `#${active?.id || ""}`;
    if (select.dataset.signature === signature) return;
    select.dataset.signature = signature;
    const current = active?.id || "";
    select.innerHTML = `<option value="">Модель…</option>` + models.map((m) => {
      const ready = ["ready", "running"].includes(m.status);
      const label = `${m.name} · ${m.source}${ready ? "" : ` (${statusLabel(m.status)})`}`;
      return `<option value="${esc(m.id)}" ${m.id === current ? "selected" : ""}>${esc(label)}</option>`;
    }).join("");
    select.value = current;
  }

  function viewTitle(view) {
    const map = {
      overview: "Overview", local: "Local Models", cloud: "Cloud AI", colab: "Google Colab",
      notebooks: "My Notebooks", downloads: "Downloads", sessions: "Active Sessions", settings: "Settings",
    };
    return map[view] || "Overview";
  }

  function setView(view) {
    ui.view = view;
    renderHeader();
    window.scrollTo({ top: 0, behavior: "smooth" });
    if (view === "colab" && ui.state?.colab?.installed) refreshColabAuth();
  }

  async function refreshColabAuth() {
    try {
      ui.colabAuth = await api("/colab/auth/status", { timeout: 60000 });
    } catch (err) {
      ui.colabAuth = { authenticated: null, reason: err.message };
    }
    renderColab();
    renderHeader();
  }

  function renderOverview() {
    const state = ui.state;
    const active = state.active_model || null;
    $("#overview-active-model").textContent = active ? active.name : "Модель не выбрана";
    const metaParts = active ? [active.source, active.provider, active.status, active.context_window ? `${active.context_window} ctx` : ""].filter(Boolean) : [];
    $("#overview-active-meta").textContent = active ? metaParts.join(" · ") : "Активируйте локальную, облачную или Colab-модель — чат и агент используют активную модель.";
    const statusNode = $("#overview-model-status");
    statusNode.textContent = active ? statusLabel(active.status) : "—";
    statusNode.className = `status-dot ${statusDot(active?.status)}`;

    const hw = state.hardware || {};
    const gpus = hw.gpus || [];
    const gpuText = gpus.length
      ? gpus.map((g) => `${g.name}${g.vram_total_gb ? ` (${g.vram_total_gb} GB)` : ""}`).join(", ")
      : "Не обнаружен";
    const accel = Number(hw.gpu_total_vram_gb || 0) > 0
      ? ([hw.cuda_available ? `CUDA ${hw.cuda_version || ""}` : "", hw.vulkan_available ? "Vulkan" : "", hw.rocm_available ? `ROCm ${hw.rocm_version || ""}` : ""].filter(Boolean).join(" · ") || "GPU")
      : "CPU only";
    const grid = [
      ["OS", hw.os_label || "—"],
      ["CPU", `${hw.cpu_model || "—"}`],
      ["Cores / Threads", `${hw.cpu_cores || 0} / ${hw.cpu_threads || 0}`],
      ["RAM", `${hw.ram_total_gb || 0} GB (свободно ${hw.ram_available_gb || 0} GB)`],
      ["GPU", gpuText],
      ["VRAM", hw.gpu_total_vram_gb ? `${hw.gpu_total_vram_gb} GB` : "—"],
      ["Accel", accel],
      ["Disk free", `${hw.disk_free_gb || 0} GB`],
    ];
    $("#hardware-grid").innerHTML = grid.map(([label, value]) => `
      <div class="kv"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>
    `).join("");
    $("#hardware-note").textContent = (hw.notes || []).join(" ") || `Профиль обновлён ${fmtDate(hw.detected_at)}.`;

    const rec = state.recommendations || {};
    const categories = rec.categories || {};
    const order = ["best_coding", "fastest", "most_compact", "best_quality", "long_context", "universal"];
    $("#recommendation-grid").innerHTML = order.map((key) => {
      const item = categories[key];
      if (!item) return "";
      const compat = item.compatibility || {};
      const tags = [
        `<span class="tag">${esc(item.quant)}</span>`,
        `<span class="tag">${Number(item.size_gb || 0).toFixed(2)} ГБ</span>`,
        `<span class="tag ${compat.level === "ok" ? "ok" : compat.level === "danger" ? "err" : "warn"}">${esc(statusLabel(compat.status))}</span>`,
        item.license ? `<span class="tag">${esc(item.license)}</span>` : "",
      ].join("");
      return `<div class="rec-card">
        <div class="rec-title">${esc(item.title || key)}</div>
        <div class="rec-model">${esc(item.model_name)}</div>
        <div class="rec-meta">${tags}</div>
        <div class="rec-reason">${esc(compat.reason || "")}</div>
        <button class="btn primary small" data-action="download" data-model="${esc(item.model_id)}" data-quant="${esc(item.quant || "")}">Install Recommended</button>
      </div>`;
    }).join("") || `<div class="empty">Рекомендации появятся после анализа оборудования.</div>`;
    $("#recommendation-date").textContent = rec.verified_at ? `Каталог проверен: ${rec.verified_at}` : "";

    const models = (state.registry && state.registry.models) || [];
    const installed = models.filter((m) => ["local", "cloud", "colab", "notebook"].includes(m.source) && ["ready", "running", "installed", "downloaded", "stopped"].includes(m.status));
    $("#installed-count").textContent = String(installed.length);
    $("#overview-installed").innerHTML = installed.slice(0, 8).map((m) => `
      <div class="list-item">
        <div class="grow"><div class="title">${esc(m.name)}</div><div class="sub">${esc(m.source)} · ${esc(statusLabel(m.status))}${m.quant ? ` · ${esc(m.quant)}` : ""}</div></div>
        ${["ready", "running"].includes(m.status)
          ? `<button class="btn small ghost" data-action="activate-model" data-id="${esc(m.id)}">Use</button>`
          : `<span class="tag warn">not ready</span>`}
      </div>
    `).join("") || `<div class="empty">Локальные и облачные модели ещё не подключены.</div>`;

    const localRunning = (state.backends && state.backends.running) || [];
    const colabSessions = (state.colab && state.colab.sessions) || [];
    $("#overview-sessions").innerHTML = [
      ...localRunning.map((s) => `<div class="list-item"><div class="grow"><div class="title">${esc(s.model_name)}</div><div class="sub">local · ${esc(s.endpoint)} · PID ${esc(s.pid)}</div></div><span class="tag ok">running</span></div>`),
      ...colabSessions.map((s) => `<div class="list-item"><div class="grow"><div class="title">Colab ${esc(s.model_name || s.name)}</div><div class="sub">${esc(s.session || s.name)} · ${esc(statusLabel(s.status))}</div></div><span class="tag ${statusDot(s.status) === "ok" ? "ok" : "warn"}">${esc(statusLabel(s.status))}</span></div>`),
    ].join("") || `<div class="empty">Нет активных сессий.</div>`;

    const downloads = (state.downloads || []).filter((d) => ["pending", "downloading", "verifying", "paused", "failed"].includes(d.status)).slice(0, 4);
    const jobs = (state.jobs || []).filter((j) => ["queued", "running"].includes(j.status)).slice(0, 3);
    $("#overview-jobs").innerHTML = [
      ...downloads.map((d) => `<div class="list-item"><div class="grow"><div class="title">${esc(d.model_name)} (${esc(d.quant)})</div><div class="sub">${esc(statusLabel(d.status))} · ${pct(d.progress)} · ${fmtSpeed(d.speed_bps)}</div></div><span class="tag ${statusDot(d.status) === "warn" ? "warn" : ""}">${esc(statusLabel(d.status))}</span></div>`),
      ...jobs.map((j) => `<div class="list-item"><div class="grow"><div class="title">${esc(j.title)}</div><div class="sub">${esc(j.message || statusLabel(j.status))} · ${pct(j.progress)}</div></div><span class="tag">${esc(statusLabel(j.status))}</span></div>`),
    ].join("") || `<div class="empty">Нет активных загрузок и задач.</div>`;

    $("#overview-events").innerHTML = (state.events || []).slice(0, 14).map((e) => `
      <div class="event-row ${esc(e.level)}">
        <span class="time">${esc(fmtDate(e.at))}</span>
        <span class="msg">${esc(e.message)}</span>
      </div>
    `).join("") || `<div class="empty">Событий пока нет.</div>`;
  }

  function modelCompatibilityFor(modelId) {
    const matrix = (ui.state.recommendations || {}).matrix || [];
    return matrix.find((row) => row.model_id === modelId) || null;
  }

  function renderLocal() {
    const state = ui.state;
    const backends = (state.backends && state.backends.backends) || [];
    const running = (state.backends && state.backends.running) || [];
    const backendRows = backends.map((b) => `
      <div class="list-item">
        <div class="grow"><div class="title">${esc(b.name)}</div><div class="sub">${esc(b.available ? (b.version || b.path) : b.note)}</div></div>
        <span class="tag ${b.available ? "ok" : "err"}">${b.available ? "available" : "not installed"}</span>
      </div>
    `).join("");
    const runningRows = running.map((s) => `
      <div class="list-item">
        <div class="grow"><div class="title">${esc(s.model_name)}</div><div class="sub">${esc(s.endpoint)} · ${esc(s.engine)} · PID ${esc(s.pid)}</div></div>
        <button class="btn small danger" data-action="stop-local" data-id="${esc(s.model_id)}">Stop</button>
      </div>
    `).join("");
    $("#runtime-status").innerHTML = (backendRows + runningRows) || `<div class="empty">Backend не найден. Установите llama.cpp.</div>`;

    const models = (state.registry && state.registry.models) || [];
    const localModels = models.filter((m) => m.source === "local");
    const catalog = state.catalog || [];
    $("#local-catalog").innerHTML = catalog.map((spec) => {
      const variants = spec.variants || [];
      const recommended = modelCompatibilityFor(spec.model_id);
      const chosen = ui.quantChoice[spec.model_id] || (recommended && recommended.quant) || (variants[0] && variants[0].quant) || "Q4_K_M";
      const variant = variants.find((v) => v.quant === chosen) || variants[0] || {};
      const installed = localModels.find((m) => (m.config && m.config.model_spec_id) === spec.model_id && m.quant === chosen)
        || localModels.find((m) => (m.config && m.config.model_spec_id) === spec.model_id);
      const compat = installed?.config?.compatibility || modelCompatibilityFor(spec.model_id);
      const compatTag = compat ? `<span class="tag ${compat.level === "ok" ? "ok" : compat.level === "danger" ? "err" : "warn"}">${esc(statusLabel(compat.status))} · RAM ${Number(compat.ram_used_gb || 0).toFixed(1)} GB</span>` : "";
      const status = installed ? statusLabel(installed.status) : "not installed";
      const dot = installed ? statusDot(installed.status) : "";
      const actions = installed
        ? `<div class="btn-row">
             ${["running"].includes(installed.status)
               ? `<button class="btn small danger" data-action="stop-local" data-id="${esc(installed.id)}">Stop</button>`
               : `<button class="btn small accent" data-action="launch-local" data-id="${esc(installed.id)}">Launch</button>`}
             <button class="btn small ghost" data-action="test-model" data-id="${esc(installed.id)}">Test</button>
             ${["ready", "running"].includes(installed.status)
               ? `<button class="btn small primary" data-action="activate-model" data-id="${esc(installed.id)}">Use in chat</button>`
               : `<span class="tag warn">сначала Test</span>`}
             <button class="btn small danger" data-action="remove-model" data-id="${esc(installed.id)}">Remove</button>
           </div>
           <div class="sub">${esc(installed.error || installed.config?.compatibility?.reason || "")}</div>`
        : `<div class="btn-row">
             <select id="quant-${esc(spec.model_id)}" data-quant-for="${esc(spec.model_id)}" aria-label="Квантование ${esc(spec.name)}">
               ${variants.map((v) => `<option value="${esc(v.quant)}" ${v.quant === chosen ? "selected" : ""}>${esc(v.quant)} · ${Number(v.size_gb || 0).toFixed(2)} ГБ</option>`).join("")}
             </select>
             <button class="btn small primary" data-action="download" data-model="${esc(spec.model_id)}">Download</button>
           </div>`;
      return `<div class="model-card">
        <div class="model-head">
          <div><div class="model-name">${esc(spec.name)}</div><div class="model-sub">${esc(spec.params_b)}B params · ${esc(spec.context_window)} ctx · ${esc(spec.license)}</div></div>
          <span class="status-line"><span class="dot ${dot}"></span>${esc(status)}</span>
        </div>
        <div class="model-desc">${esc(spec.description)}</div>
        <div class="spec-row">
          <span class="tag">${esc(variant.quant || chosen)}</span>
          <span class="tag">${Number(variant.size_gb || 0).toFixed(2)} ГБ</span>
          ${compatTag}
          <span class="tag">${esc((spec.tags || []).slice(0, 3).join(" · "))}</span>
        </div>
        ${actions}
        <div class="inline-row">
          <a class="small" href="${esc(safeUrl(spec.source_url))}" target="_blank" rel="noopener noreferrer">Источник и лицензия</a>
        </div>
      </div>`;
    }).join("");
  }

  function renderCloud() {
    const state = ui.state;
    const providers = (state.cloud && state.cloud.providers) || [];
    const customProviders = (state.cloud && state.cloud.custom_providers) || [];
    const keyBackend = state.cloud?.key_backend || state.settings_meta?.key_backend || "—";
    $("#custom-providers").innerHTML = customProviders.map((p) => `
      <div class="list-item">
        <div class="grow">
          <div class="title">${esc(p.name)} · ${esc(p.model)}</div>
          <div class="sub">${esc(p.endpoint)} · ctx ${esc(p.context_window)} · ${p.has_key ? `key ${esc(p.key_masked)}` : "без ключа"}</div>
        </div>
        <span class="tag ${p.status === "ready" ? "ok" : "warn"}">${esc(statusLabel(p.status))}</span>
        <button class="btn small ghost" data-action="custom-key" data-id="${esc(p.id)}" data-name="${esc(p.name)}">Update key</button>
        <button class="btn small ghost" data-action="custom-test" data-id="${esc(p.id)}">Test</button>
        <button class="btn small primary" data-action="custom-connect" data-id="${esc(p.id)}">Connect</button>
        <button class="btn small danger" data-action="custom-delete" data-id="${esc(p.id)}">Delete</button>
      </div>
    `).join("") || `<div class="empty">Свои провайдеры пока не добавлены.</div>`;
    $("#key-backend-pill").textContent = `Key storage: ${keyBackend}`;
    $("#cloud-providers").innerHTML = providers.map((p) => {
      const statusClass = statusDot(p.status);
      const models = p.models || [];
      const rows = models.map((m) => `
        <tr>
          <td>${esc(m.model)}</td>
          <td>${esc(m.context_window || "—")}</td>
          <td><span class="status-line"><span class="dot ${statusDot(m.status)}"></span>${esc(statusLabel(m.status))}</span></td>
          <td><button class="btn small ghost" data-action="connect-cloud" data-node="${esc(m.id)}">Connect</button></td>
        </tr>
      `).join("");
      return `<div class="provider-card">
        <div class="provider-head">
          <div>
            <div class="provider-name">${esc(p.provider)}</div>
            <div class="provider-meta">${p.free_tier ? "Free tier" : "Проверьте условия"} · ${esc(p.auth_optional ? "key optional" : p.requires_key ? "key required" : "no key")} · ${esc(p.env_key || "—")}</div>
          </div>
          <span class="status-line"><span class="dot ${statusClass}"></span>${esc(statusLabel(p.status))}</span>
        </div>
        <div class="provider-notes">${esc(p.notes || "")}</div>
        <div class="spec-row">
          <span class="tag ${p.has_key ? "ok" : "warn"}">${p.has_key ? `key: ${esc(p.key_masked)}` : "key отсутствует"}</span>
          <span class="tag">ctx ${esc(p.context_window || "—")}</span>
          <span class="tag">проверено: ${esc(fmtDate(p.last_checked))}</span>
        </div>
        <div class="small muted">Квота: ${esc(p.free_quota || "—")}</div>
        <div class="small muted">Лимиты: ${esc(p.request_limits || "—")}</div>
        <div class="btn-row">
          <button class="btn small primary" data-action="save-key" data-provider="${esc(p.provider)}">${p.has_key ? "Update key" : "Add API key"}</button>
          <button class="btn small ghost" data-action="check-provider" data-provider="${esc(p.provider)}">Check key</button>
          ${p.has_key ? `<button class="btn small danger" data-action="delete-key" data-provider="${esc(p.provider)}">Delete key</button>` : ""}
          <a class="btn small ghost" href="${esc(safeUrl(p.docs_url))}" target="_blank" rel="noopener noreferrer">Docs</a>
          <a class="btn small ghost" href="${esc(safeUrl(p.keys_url))}" target="_blank" rel="noopener noreferrer">Get key</a>
        </div>
        <div class="table-wrap">
          <table class="model-table">
            <thead><tr><th>Model</th><th>Context</th><th>Status</th><th></th></tr></thead>
            <tbody>${rows || `<tr><td colspan="4" class="muted">Модели не обнаружены.</td></tr>`}</tbody>
          </table>
        </div>
      </div>`;
    }).join("") || `<div class="empty">Каталог облачных провайдеров недоступен.</div>`;
  }

  function renderColab() {
    const state = ui.state;
    const colab = state.colab || {};
    const auth = ui.colabAuth || colab.auth || {};
    const installed = Boolean(colab.installed);
    const authOk = auth.authenticated === true;
    const authUnknown = auth.authenticated === null || auth.authenticated === undefined;
    const pill = $("#colab-status-pill");
    pill.textContent = !installed ? "CLI не установлен" : authOk ? "Authenticated" : authUnknown ? "Auth не проверен" : "Требуется авторизация";
    pill.className = `pill ${!installed ? "err" : authOk ? "ok" : "warn"}`;
    const rows = [
      `<div class="list-item"><div class="grow"><div class="title">CLI</div><div class="sub">${installed ? esc(colab.version || colab.binary || "установлен") : "не установлен"}</div></div><span class="tag ${installed ? "ok" : "err"}">${installed ? "ready" : "missing"}</span></div>`,
      `<div class="list-item"><div class="grow"><div class="title">Авторизация Google</div><div class="sub">${esc(auth.reason || auth.output || (authOk ? "аккаунт подключён" : "проверьте статус"))}</div></div><span class="tag ${authOk ? "ok" : authUnknown ? "warn" : "err"}">${authOk ? "authenticated" : authUnknown ? "unknown" : "required"}</span></div>`,
      `<div class="list-item"><div class="grow"><div class="title">Команды CLI</div><div class="sub">${esc((colab.commands || []).join(", ") || "—")}</div></div></div>`,
    ];
    if (colab.platform_note) rows.push(`<div class="notice warn">${esc(colab.platform_note)}</div>`);
    $("#colab-status").innerHTML = rows.join("");

    const catalog = (state.colab_catalog && state.colab_catalog.models) || [];
    $("#colab-catalog").innerHTML = catalog.map((item) => {
      const compat = item.compatibility || {};
      const chosen = ui.quantChoice[`colab-${item.model_id}`] || item.quant;
      return `<div class="model-card">
        <div class="model-head">
          <div><div class="model-name">${esc(item.model_name)}</div><div class="model-sub">${esc(item.quant)} · ${Number(item.size_gb || 0).toFixed(2)} ГБ · ctx ${esc(item.context_window)}</div></div>
          <span class="tag ${compat.level === "ok" ? "ok" : "warn"}">${esc(statusLabel(compat.status))}</span>
        </div>
        <div class="model-desc">${esc(item.description || "")}</div>
        <div class="spec-row"><span class="tag">${esc(item.license)}</span><span class="tag">${esc(compat.speed || "")}</span>${item.recommended ? `<span class="tag ok">recommended</span>` : ""}</div>
        <div class="rec-reason">${esc(compat.reason || "")}</div>
        <button class="btn primary small" data-action="launch-colab" data-model="${esc(item.model_id)}" data-quant="${esc(chosen)}">Launch on Google Colab</button>
      </div>`;
    }).join("") || `<div class="empty">Нет моделей, помещающихся в бесплатный T4. Проверьте статус Colab.</div>`;
    const note = (state.colab_catalog && state.colab_catalog.note) || "";
    if (note) {
      let node = $("#colab-note");
      if (!node) {
        node = document.createElement("div");
        node.id = "colab-note";
        node.className = "notice";
        $("#view-colab").insertBefore(node, $("#colab-catalog"));
      }
      node.textContent = note;
    }

    const jobs = (state.jobs || []).filter((job) => job.kind === "colab");
    const latest = jobs[0];
    const bar = $("#colab-progress");
    const log = $("#colab-job-log");
    if (latest) {
      $("#colab-job-title").textContent = `${latest.title} · ${statusLabel(latest.status)}`;
      bar.style.width = pct(latest.progress);
      bar.className = `progress-bar ${latest.status === "error" ? "warn" : latest.status === "success" ? "ok" : ""}`;
      $("#colab-job-message").textContent = latest.error || latest.message || "Выполняется…";
      log.textContent = (latest.logs || []).slice(-160).join("\n") || "Лог пока пуст.";
      log.scrollTop = log.scrollHeight;
    } else {
      $("#colab-job-title").textContent = "";
      bar.style.width = "0%";
      $("#colab-job-message").textContent = "Запуск ещё не начат.";
      log.textContent = "Лог появится здесь.";
    }

    const sessions = (state.colab && state.colab.sessions) || [];
    const colabModels = (state.registry?.models || []).filter((m) => m.source === "colab");
    const header = `<thead><tr><th>Session</th><th>Model</th><th>Device</th><th>Status</th><th>Created</th><th>Actions</th></tr></thead>`;
    const body = sessions.map((s) => {
      const model = colabModels.find((m) => m.config?.session === s.name);
      return `
      <tr>
        <td>${esc(s.name)}</td>
        <td>${esc(s.model_name || "—")}</td>
        <td>${esc(s.device || "—")}</td>
        <td><span class="status-line"><span class="dot ${statusDot(s.status)}"></span>${esc(statusLabel(s.status))}</span></td>
        <td>${esc(fmtDate(s.created_at))}</td>
        <td class="btn-row">
          <button class="btn small ghost" data-action="colab-session" data-session="${esc(s.name)}" data-act="test">Reconnect</button>
          <button class="btn small ghost" data-action="colab-session" data-session="${esc(s.name)}" data-act="restart">Restart kernel</button>
          <button class="btn small ghost" data-action="colab-session" data-session="${esc(s.name)}" data-act="logs">Logs</button>
          <button class="btn small ghost" data-action="colab-session" data-session="${esc(s.name)}" data-act="notebook">Notebook</button>
          ${model ? `<button class="btn small danger" data-action="remove-model" data-id="${esc(model.id)}">Remove model</button>` : ""}
          <button class="btn small danger" data-action="colab-session" data-session="${esc(s.name)}" data-act="stop">Stop</button>
        </td>
      </tr>
    `;
    }).join("");
    $("#colab-sessions").innerHTML = header + `<tbody>${body || `<tr><td colspan="6" class="muted">Сессий пока нет.</td></tr>`}</tbody>`;
  }

  function renderNotebooks() {
    const state = ui.state;
    const notebooks = (state.notebooks && state.notebooks.notebooks) || [];
    $("#notebook-list").innerHTML = notebooks.map((nb) => {
      const security = nb.security || {};
      const findings = security.findings || [];
      const risk = security.risk_level || "unknown";
      const open = ui.notebookOpen.has(nb.id);
      const requires = Boolean(security.requires_confirmation);
      const confirmed = ui.notebookConfirm.has(nb.id);
      const findingRows = findings.slice(0, 24).map((f) => `<div class="finding ${esc(f.severity)}"><strong>${esc(f.severity)}</strong> · ${esc(f.title)}</div>`).join("");
      return `<div class="notebook-card">
        <div class="nb-head">
          <div><div class="nb-name">${esc(nb.name)}</div><div class="muted small">${esc(nb.original_path)}</div></div>
          <span class="tag ${risk === "critical" || risk === "high" ? "err" : risk === "medium" ? "warn" : "ok"}">${esc(risk)}</span>
        </div>
        <div class="spec-row">
          <span class="tag">${esc(statusLabel(nb.status))}</span>
          <span class="tag">${esc(nb.run_mode)}</span>
          <span class="tag">${esc(security.code_cells || 0)} code cells</span>
          ${security.has_server ? `<span class="tag warn">server</span>` : ""}
          ${security.requires_gpu ? `<span class="tag warn">GPU</span>` : ""}
        </div>
        <div class="small muted">${esc(security.summary || "")}</div>
        ${nb.connection && nb.connection.endpoint ? `<div class="small">Endpoint: <code>${esc(nb.connection.endpoint)}</code></div>` : ""}
        ${requires ? `<div class="nb-danger">Этот блокнот содержит потенциально опасные операции${security.has_server ? " и публикует сетевой сервис" : ""}. Оригинал сохранён без изменений, но код будет исполняться с вашими правами.</div>` : ""}
        ${open ? `<div class="nb-findings">${findingRows || `<div class="muted small">Опасных шаблонов не найдено.</div>`}
          <div class="small muted">Импорты: ${esc((security.imports || []).join(", ") || "—")}</div>
          <div class="small muted">Model hints: ${esc((security.model_hints || []).join(", ") || "не обнаружены")}</div>
        </div>` : ""}
        ${requires ? `<label class="check"><input type="checkbox" data-action="notebook-confirm" data-id="${esc(nb.id)}" ${confirmed ? "checked" : ""}/> Я проверил отчёт и разрешаю запуск недоверенного кода</label>` : ""}
        <div class="btn-row">
          <button class="btn small ghost" data-action="notebook-toggle" data-id="${esc(nb.id)}">${open ? "Скрыть отчёт" : "Отчёт"}</button>
          <button class="btn small ghost" data-action="notebook-settings" data-id="${esc(nb.id)}">Settings</button>
          <button class="btn small ghost" data-action="notebook-rename" data-id="${esc(nb.id)}">Rename</button>
          <button class="btn small ghost" data-action="notebook-duplicate" data-id="${esc(nb.id)}">Duplicate</button>
          ${nb.status === "running"
            ? `<button class="btn small danger" data-action="notebook-stop" data-id="${esc(nb.id)}">Stop</button>`
            : `<button class="btn small primary" data-action="notebook-run" data-id="${esc(nb.id)}" ${requires && !confirmed ? "disabled" : ""}>Launch</button>`}
          <button class="btn small ghost" data-action="notebook-logs" data-id="${esc(nb.id)}">Logs</button>
          <button class="btn small ghost" data-action="notebook-results" data-id="${esc(nb.id)}">Results</button>
          <button class="btn small ghost" data-action="notebook-connect" data-id="${esc(nb.id)}">Connect model</button>
          <button class="btn small danger" data-action="notebook-remove" data-id="${esc(nb.id)}">Remove</button>
        </div>
      </div>`;
    }).join("") || `<div class="empty">Добавьте .ipynb, чтобы VortexCode проверил его и предложил подключение модели.</div>`;
  }

  function renderDownloads() {
    const downloads = (ui.state.downloads || []);
    $("#downloads-list").innerHTML = downloads.map((d) => {
      const actions = [`<button class="btn small ghost" data-action="retry-download" data-id="${esc(d.id)}" ${d.status === "failed" ? "" : "disabled"}>Retry</button>`];
      if (["downloading", "pending", "verifying"].includes(d.status)) {
        actions.push(`<button class="btn small ghost" data-action="pause-download" data-id="${esc(d.id)}">Pause</button>`);
        actions.push(`<button class="btn small danger" data-action="cancel-download" data-id="${esc(d.id)}">Cancel</button>`);
      } else if (d.status === "paused") {
        actions.push(`<button class="btn small primary" data-action="resume-download" data-id="${esc(d.id)}">Resume</button>`);
        actions.push(`<button class="btn small danger" data-action="cancel-download" data-id="${esc(d.id)}">Cancel</button>`);
      } else {
        actions.push(`<button class="btn small danger" data-action="forget-download" data-id="${esc(d.id)}">Remove from list</button>`);
      }
      const barClass = d.status === "failed" ? "warn" : d.status === "completed" ? "ok" : "";
      return `<div class="download-card">
        <div class="download-head">
          <div><div class="download-name">${esc(d.model_name)} · ${esc(d.quant)}</div><div class="download-stats">
            <span>${esc(statusLabel(d.status))}</span>
            <span>${fmtBytes(d.downloaded_bytes)} / ${fmtBytes(d.total_bytes)}</span>
            <span>${fmtSpeed(d.speed_bps)}</span>
            <span>ETA ${esc(fmtEta(d.eta_seconds))}</span>
            ${d.sha256 ? `<span>sha256: ${esc(d.sha256.slice(0, 12))}…</span>` : ""}
          </div></div>
          <div class="download-actions">${actions.join("")}</div>
        </div>
        <div class="progress-shell"><div class="progress-bar ${barClass}" style="width:${pct(d.progress)}"></div></div>
        ${d.error ? `<div class="small muted">${esc(d.error)}</div>` : ""}
      </div>`;
    }).join("") || `<div class="empty">Загрузок пока нет.</div>`;
    const history = (ui.state.testing_history || []).slice(0, 12);
    $("#testing-history").innerHTML = history.map((row) => {
      const model = (ui.state.registry?.models || []).find((m) => m.id === row.model_id);
      return `<div class="list-item">
        <div class="grow"><div class="title">${esc(model?.name || row.model_id)}</div><div class="sub">${esc(fmtDate(row.checked_at))} · ${esc(row.ok ? "passed" : "failed")}${row.latency_ms ? ` · ${Number(row.latency_ms).toFixed(0)} ms` : ""}</div></div>
        <span class="tag ${row.ok ? "ok" : "err"}">${row.ok ? "OK" : "FAIL"}</span>
      </div>`;
    }).join("") || `<div class="empty">Тесты ещё не запускались.</div>`;
  }

  function renderSessions() {
    const state = ui.state;
    const running = (state.backends && state.backends.running) || [];
    $("#local-sessions").innerHTML = running.map((s) => `
      <div class="list-item">
        <div class="grow"><div class="title">${esc(s.model_name)}</div><div class="sub">${esc(s.endpoint)} · ${esc(s.engine)} · PID ${esc(s.pid)} · запущено ${esc(fmtDate(s.started_at))}</div></div>
        <button class="btn small danger" data-action="stop-local" data-id="${esc(s.model_id)}">Stop</button>
      </div>
    `).join("") || `<div class="empty">Локальные серверы не запущены.</div>`;

    const colab = (state.colab && state.colab.sessions) || [];
    const notebooks = (state.notebooks && state.notebooks.notebooks) || [];
    const remote = [
      ...colab.map((s) => `<div class="list-item"><div class="grow"><div class="title">Colab: ${esc(s.model_name || s.name)}</div><div class="sub">${esc(s.name)} · ${esc(statusLabel(s.status))} · ${esc(s.device || "")}</div></div>
        <button class="btn small ghost" data-action="colab-session" data-session="${esc(s.name)}" data-act="logs">Logs</button>
        <button class="btn small danger" data-action="colab-session" data-session="${esc(s.name)}" data-act="stop">Stop</button></div>`),
      ...notebooks.filter((n) => ["running", "completed", "ready"].includes(n.status)).map((n) => `<div class="list-item"><div class="grow"><div class="title">Notebook: ${esc(n.name)}</div><div class="sub">${esc(n.run_mode)} · ${esc(statusLabel(n.status))}${n.connection?.endpoint ? ` · ${esc(n.connection.endpoint)}` : ""}</div></div>
        <button class="btn small ghost" data-action="notebook-logs" data-id="${esc(n.id)}">Logs</button>
        ${n.status === "running" ? `<button class="btn small danger" data-action="notebook-stop" data-id="${esc(n.id)}">Stop</button>` : ""}</div>`),
    ];
    $("#remote-sessions").innerHTML = remote.join("") || `<div class="empty">Удалённые сессии отсутствуют.</div>`;

    const jobs = (state.jobs || []).filter((j) => ["queued", "running"].includes(j.status));
    $("#sessions-jobs").innerHTML = jobs.map((j) => `
      <div class="list-item">
        <div class="grow"><div class="title">${esc(j.title)}</div><div class="sub">${esc(j.message || statusLabel(j.status))} · ${pct(j.progress)}</div></div>
        <span class="tag">${esc(statusLabel(j.status))}</span>
      </div>
    `).join("") || `<div class="empty">Активных задач нет.</div>`;
  }

  function populateSettings() {
    const state = ui.state;
    const s = state.settings || {};
    const g = s.generation || {};
    $("#set-models-dir").value = state.settings_meta?.models_dir || s.models_dir || "";
    $("#set-quant").value = s.preferred_quant || "Q4_K_M";
    $("#set-backend").value = s.local_backend || "auto";
    $("#set-max-download").value = s.max_download_gb ?? 200;
    $("#set-gpu-layers").value = s.gpu_layers ?? -1;
    $("#set-temperature").value = g.temperature ?? 0.2;
    $("#set-top-p").value = g.top_p ?? 0.9;
    $("#set-max-tokens").value = g.max_tokens ?? 2048;
    $("#set-num-ctx").value = g.num_ctx ?? 8192;
    $("#set-reasoning").value = g.reasoning_level || "medium";
    $("#set-colab-device").value = s.colab_device || "auto";
    $("#set-colab-session").value = s.colab_session_name || "vortex";
    $("#set-colab-timeout").value = s.colab_timeout_seconds || 1800;
    $("#set-notebook-policy").value = s.notebook_policy || "confirm";
    $("#set-auto-start").checked = Boolean(s.auto_start_local);
    $("#set-auto-recovery").checked = Boolean(s.auto_recovery);
    const models = (state.registry && state.registry.models) || [];
    const options = [`<option value="">— не выбрана —</option>`].concat(models.map((m) => `<option value="${esc(m.id)}">${esc(m.name)} (${esc(m.source)})</option>`));
    $("#set-default-model").innerHTML = options.join("");
    $("#set-default-model").value = s.default_model_id || "";
    $("#set-fallback-model").innerHTML = options.join("");
    $("#set-fallback-model").value = s.fallback_model_id || "";
    ui.settingsPopulated = true;
    const tokenInput = $("#control-token");
    if (tokenInput) tokenInput.value = token();
  }

  function renderSettingsMeta() {
    const state = ui.state;
    const meta = state.settings_meta || {};
    $("#settings-meta").innerHTML = [
      ["State directory", meta.data_dir || "—"],
      ["Models directory", meta.models_dir || "—"],
      ["Key storage", meta.key_backend || "—"],
      ["Downloads", String((state.downloads || []).length)],
      ["Registered models", String((state.registry && state.registry.models || []).length)],
    ].map(([k, v]) => `<div class="kv"><span>${esc(k)}</span><strong>${esc(v)}</strong></div>`).join("");
  }

  async function saveSettings() {
    const body = {
      settings: {
        models_dir: $("#set-models-dir").value.trim(),
        preferred_quant: $("#set-quant").value,
        local_backend: $("#set-backend").value,
        max_download_gb: Number($("#set-max-download").value || 0),
        gpu_layers: Number($("#set-gpu-layers").value || -1),
        default_model_id: $("#set-default-model").value,
        fallback_model_id: $("#set-fallback-model").value,
        colab_device: $("#set-colab-device").value,
        colab_session_name: $("#set-colab-session").value.trim() || "vortex",
        colab_timeout_seconds: Number($("#set-colab-timeout").value || 1800),
        notebook_policy: $("#set-notebook-policy").value,
        auto_start_local: $("#set-auto-start").checked,
        auto_recovery: $("#set-auto-recovery").checked,
        generation: {
          temperature: Number($("#set-temperature").value || 0.2),
          top_p: Number($("#set-top-p").value || 0.9),
          max_tokens: Number($("#set-max-tokens").value || 2048),
          num_ctx: Number($("#set-num-ctx").value || 8192),
          reasoning_level: $("#set-reasoning").value,
        },
      },
    };
    const result = await api("/settings", { method: "PUT", body });
    toast("Настройки сохранены.", "ok");
    ui.settingsPopulated = false;
    await loadState();
  }

  function openModal(title, bodyHtml, actions) {
    if (!$("#modal-backdrop")) return;
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = bodyHtml;
    $("#modal-actions").innerHTML = "";
    (actions || []).forEach((action) => {
      const btn = document.createElement("button");
      btn.className = `btn ${action.kind || ""}`;
      btn.textContent = action.label;
      btn.addEventListener("click", action.onClick);
      $("#modal-actions").appendChild(btn);
    });
    $("#modal-backdrop").hidden = false;
    ui.modalOpen = true;
  }

  function closeModal() {
    $("#modal-backdrop").hidden = true;
    ui.modalOpen = false;
    if (ui.authTimer) {
      clearInterval(ui.authTimer);
      ui.authTimer = null;
    }
  }

  function openTokenHelp() {
    openModal("Control token", `<p class="muted">Сервер требует X-Vortex-Token. Введите токен из переменной окружения VORTEX_CONTROL_TOKEN.</p><input id="modal-token" type="password" placeholder="token" />`, [
      { label: "Сохранить", kind: "primary", onClick: () => { localStorage.setItem("vortex.controlToken", $("#modal-token").value.trim()); closeModal(); loadState(false); } },
      { label: "Закрыть", kind: "ghost", onClick: closeModal },
    ]);
  }

  function openCloudKeyModal(provider) {
    openModal(`API-ключ: ${provider}`, `
      <p class="muted">Ключ будет проверен реальным запросом и сохранён в системном хранилище секретов (${esc(ui.state.settings_meta?.key_backend || "—")}).</p>
      <input id="modal-key" type="password" placeholder="Вставьте API-ключ" autocomplete="off" />
    `, [
      { label: "Проверить и сохранить", kind: "primary", onClick: async () => {
        const key = $("#modal-key").value.trim();
        if (!key) { toast("Ключ пуст.", "warn"); return; }
        try {
          const result = await api("/cloud/key", { method: "POST", body: { provider, key } });
          if (result.ok) {
            toast(`Ключ ${provider} сохранён: ${result.masked || ""}`, "ok");
            closeModal();
            await loadState();
          } else {
            toast(result.error || "Ключ не прошёл проверку.", "err", 8000);
          }
        } catch (err) { toast(err.message, "err", 8000); }
      } },
      { label: "Отмена", kind: "ghost", onClick: closeModal },
    ]);
  }

  function openHistoryModal(title, text) {
    openModal(title, `<pre class="modal-pre">${esc(text)}</pre>`, [{ label: "Закрыть", kind: "ghost", onClick: closeModal }]);
  }

  async function openNotebookSettings(id) {
    const nb = (ui.state.notebooks?.notebooks || []).find((item) => item.id === id);
    if (!nb) return;
    const settings = nb.settings || {};
    openModal("Настройки блокнота", `
      <div class="form-stack">
        <label>Endpoint модели (OpenAI-compatible)<input id="nb-endpoint" type="text" value="${esc(settings.endpoint || nb.connection?.endpoint || "")}" placeholder="http://127.0.0.1:8000/v1" /></label>
        <label>Имя модели на endpoint<input id="nb-model-name" type="text" value="${esc(settings.model_name || "default")}" /></label>
        <label>Режим запуска<select id="nb-run-mode"><option value="local" ${nb.run_mode === "local" ? "selected" : ""}>Local</option><option value="colab" ${nb.run_mode === "colab" ? "selected" : ""}>Colab</option></select></label>
        <label>Таймаут, секунд<input id="nb-timeout" type="number" min="60" value="${esc(settings.timeout_seconds || 900)}" /></label>
      </div>
    `, [
      { label: "Сохранить", kind: "primary", onClick: async () => {
        try {
          await api(`/notebooks/${encodeURIComponent(id)}/settings`, { method: "POST", body: { settings: {
            endpoint: $("#nb-endpoint").value.trim(),
            model_name: $("#nb-model-name").value.trim(),
            run_mode: $("#nb-run-mode").value,
            timeout_seconds: Number($("#nb-timeout").value || 900),
          } } });
          toast("Настройки блокнота сохранены.", "ok");
          closeModal();
          await loadState();
        } catch (err) { toast(err.message, "err", 8000); }
      } },
      { label: "Отмена", kind: "ghost", onClick: closeModal },
    ]);
  }

  async function launchColabFromCatalog(modelId, quant) {
    try {
      if (ui.state?.colab?.installed) {
        try {
          const auth = await api("/colab/auth/status", { timeout: 60000 });
          if (auth.authenticated === false) {
            toast("Сначала авторизуйте Google — открою окно авторизации.", "warn", 7000);
            await startColabAuth();
            return;
          }
        } catch (_) {
          /* статус неизвестен — пробуем запуск, CLI сам сообщит об ошибке */
        }
      }
      toast("Создаю Colab Autopilot job…", "info");
      const result = await api("/colab/launch", { method: "POST", body: { model_id: modelId, quant } });
      toast(`Job ${result.job.id} запущен. Прогресс в разделе Google Colab.`, "ok");
      await loadState();
    } catch (err) { toast(err.message, "err", 9000); }
  }

  async function handleAction(action, el) {
    const id = el.dataset.id || "";
    switch (action) {
      case "go": setView(el.dataset.view); return;
      case "download": {
        const modelId = el.dataset.model;
        const select = document.getElementById(`quant-${modelId}`);
        const quant = el.dataset.quant || (select && select.value) || null;
        try {
          toast("Запускаю загрузку…", "info");
          await api("/download", { method: "POST", body: { model_id: modelId, quant } });
          toast("Загрузка добавлена в очередь.", "ok");
          await loadState();
        } catch (err) { toast(err.message, "err", 8000); }
        return;
      }
      case "activate-model": {
        try {
          const result = await api(`/models/${encodeURIComponent(id)}/activate`, { method: "POST" });
          toast(`Активная модель: ${result.model?.name || id}`, "ok");
          await loadState();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "launch-local": {
        try {
          const result = await api("/local/launch", { method: "POST", body: { model_id: id, test: true } });
          toast(`Запуск модели: job ${result.job.id}`, "info");
          await loadState();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "stop-local": {
        if (!confirm("Остановить локальный сервер модели?")) return;
        try { await api("/local/stop", { method: "POST", body: { model_id: id } }); toast("Остановлено.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "test-model": {
        try { const result = await api(`/models/${encodeURIComponent(id)}/test`, { method: "POST" }); toast(`Тест запущен: job ${result.job.id}`, "info"); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "remove-model": {
        if (!confirm("Удалить модель из реестра и удалить скачанный файл?")) return;
        try { await api(`/models/${encodeURIComponent(id)}?delete_files=true`, { method: "DELETE" }); toast("Модель удалена.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "pause-download": await downloadAction(id, "pause"); return;
      case "resume-download": await downloadAction(id, "resume"); return;
      case "cancel-download": if (!confirm("Отменить загрузку и удалить частичный файл?")) return; await downloadAction(id, "cancel"); return;
      case "retry-download": await downloadAction(id, "retry"); return;
      case "forget-download": await removeDownload(id); return;
      case "install-runtime": {
        try { const result = await api("/runtime/install", { method: "POST" }); toast(`Установка llama.cpp: job ${result.job.id}`, "info"); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "save-key": openCloudKeyModal(el.dataset.provider); return;
      case "check-provider": {
        try {
          const result = await api("/cloud/check", { method: "POST", body: { provider: el.dataset.provider } });
          toast(result.ok ? `Провайдер ${el.dataset.provider}: ${result.latency_ms || 0} мс` : (result.error || "Проверка не прошла."), result.ok ? "ok" : "err", 8000);
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "delete-key": {
        if (!confirm(`Удалить API-ключ ${el.dataset.provider}?`)) return;
        try { await api(`/cloud/key?provider=${encodeURIComponent(el.dataset.provider)}`, { method: "DELETE" }); toast("Ключ удалён.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "connect-cloud": {
        try { const result = await api("/cloud/connect", { method: "POST", body: { node_id: el.dataset.node } }); toast(`Модель подключена: job ${result.job_id}`, "ok"); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "custom-key": {
        openModal(`API-ключ: ${el.dataset.name || id}`, `
          <p class="muted">Ключ сохранится в защищённом хранилище и будет проверен запросом к провайдеру.</p>
          <input id="modal-custom-key" type="password" placeholder="Вставьте API-ключ" autocomplete="off" />
        `, [
          { label: "Сохранить и проверить", kind: "primary", onClick: async () => {
            const key = $("#modal-custom-key").value.trim();
            if (!key) { toast("Ключ пуст.", "warn"); return; }
            try {
              const result = await api(`/cloud/custom/${encodeURIComponent(id)}/key`, { method: "POST", body: { key } });
              toast(result.test?.ok ? "Ключ сохранён, провайдер работает." : (result.test?.error || "Ключ сохранён, но тест не прошёл."), result.test?.ok ? "ok" : "warn", 9000);
              closeModal();
              await loadState();
            } catch (err) { toast(err.message, "err", 9000); }
          } },
          { label: "Отмена", kind: "ghost", onClick: closeModal },
        ]);
        return;
      }
      case "custom-test": {
        try {
          const result = await api(`/cloud/custom/${encodeURIComponent(id)}/test`, { method: "POST" });
          toast(result.ok ? `Провайдер доступен: ${result.latency_ms || 0} мс` : (result.error || "Тест не прошёл."), result.ok ? "ok" : "err", 9000);
          await loadState();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "custom-connect": {
        try {
          const result = await api(`/cloud/custom/${encodeURIComponent(id)}/connect`, { method: "POST" });
          toast(`Подключено и активировано: ${result.model?.name || id}`, "ok");
          await loadState();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "custom-delete": {
        if (!confirm("Удалить этого провайдера и его ключ?")) return;
        try { await api(`/cloud/custom/${encodeURIComponent(id)}`, { method: "DELETE" }); toast("Провайдер удалён.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "refresh-cloud": {
        try { const result = await api("/cloud/refresh", { method: "POST" }); toast(`Каталог обновлён (+${result.added || 0}).`, "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "install-colab": {
        try { const result = await api("/colab/install", { method: "POST" }); toast(`Установка Colab CLI: job ${result.job.id}`, "info"); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "colab-login": await startColabAuth(); return;
      case "colab-auth-status": {
        try {
          const result = await api("/colab/auth/status", { timeout: 60000 });
          ui.colabAuth = result;
          toast(result.authenticated ? "Google авторизован." : (result.reason || "Требуется авторизация."), result.authenticated ? "ok" : "warn", 8000);
          renderColab();
          renderHeader();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "colab-recover": {
        try { const result = await api("/colab/recover", { method: "POST" }); toast(`Восстановление: ${result.colab?.sessions?.length || 0} сессий.`, "ok"); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "launch-colab": await launchColabFromCatalog(el.dataset.model, el.dataset.quant); return;
      case "colab-session": await colabSessionAction(el.dataset.session, el.dataset.act); return;
      case "notebook-confirm": return;
      case "notebook-toggle": {
        if (ui.notebookOpen.has(id)) ui.notebookOpen.delete(id); else ui.notebookOpen.add(id);
        renderNotebooks(); return;
      }
      case "notebook-settings": openNotebookSettings(id); return;
      case "notebook-rename": {
        const nb = (ui.state.notebooks?.notebooks || []).find((item) => item.id === id);
        const name = prompt("Новое имя блокнота:", nb?.name || "");
        if (!name) return;
        try { await api(`/notebooks/${encodeURIComponent(id)}/rename`, { method: "POST", body: { name } }); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "notebook-duplicate": {
        try { await api(`/notebooks/${encodeURIComponent(id)}/duplicate`, { method: "POST" }); toast("Копия создана.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "notebook-run": {
        const nb = (ui.state.notebooks?.notebooks || []).find((item) => item.id === id);
        if (!nb) return;
        if (nb.security?.requires_confirmation && !ui.notebookConfirm.has(id)) {
          toast("Сначала подтвердите запуск недоверенного кода.", "warn");
          return;
        }
        try {
          let confirmation = null;
          if (nb.security?.requires_confirmation) {
            const tokenResult = await api(`/notebooks/${encodeURIComponent(id)}/confirm`, { method: "POST" });
            confirmation = tokenResult.confirmation_token;
          }
          await api(`/notebooks/${encodeURIComponent(id)}/launch`, { method: "POST", body: { confirmation } });
          toast("Блокнот запускается. Смотрите логи.", "info");
          await loadState();
        } catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "notebook-stop": {
        try { await api(`/notebooks/${encodeURIComponent(id)}/stop`, { method: "POST" }); toast("Остановлено.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "notebook-logs": {
        try { const result = await api(`/notebooks/${encodeURIComponent(id)}/logs?tail=250`); openHistoryModal("Логи блокнота", (result.logs || []).join("\n") || "Логов нет."); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "notebook-results": {
        try { const result = await api(`/notebooks/${encodeURIComponent(id)}/results`); openHistoryModal("Результаты блокнота", (result.outputs || []).join("\n\n") || "Результатов нет."); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "notebook-connect": {
        try { const result = await api(`/notebooks/${encodeURIComponent(id)}/connect`, { method: "POST" }); toast(result.ok ? "Модель блокнота подключена." : (result.test?.error || "Не удалось подключить."), result.ok ? "ok" : "err", 9000); await loadState(); }
        catch (err) { toast(err.message, "err", 9000); }
        return;
      }
      case "notebook-remove": {
        if (!confirm("Удалить блокнот из VortexCode? Оригинальный файл пользователя не изменяется.")) return;
        try { await api(`/notebooks/${encodeURIComponent(id)}`, { method: "DELETE" }); toast("Блокнот удалён.", "ok"); await loadState(); }
        catch (err) { toast(err.message, "err"); }
        return;
      }
      case "chat-test": return;
      case "token-save": return;
      default: return;
    }
  }

  async function downloadAction(taskId, action) {
    try {
      await api(`/downloads/${encodeURIComponent(taskId)}/${action}`, { method: "POST" });
      toast(`Загрузка: ${action}.`, "ok");
      await loadState();
    } catch (err) { toast(err.message, "err", 8000); }
  }

  async function removeDownload(taskId) {
    try { await api(`/downloads/${encodeURIComponent(taskId)}`, { method: "DELETE" }); await loadState(); }
    catch (err) { toast(err.message, "err"); }
  }

  async function colabSessionAction(session, action) {
    try {
      if (action === "test") {
        const model = (ui.state.registry?.models || []).find((m) => m.source === "colab" && m.config?.session === session);
        if (!model) {
          toast("Сессия не зарегистрирована в реестре. Выполняю recover.", "warn");
          await api("/colab/recover", { method: "POST" });
        } else {
          await api(`/models/${encodeURIComponent(model.id)}/test`, { method: "POST" });
        }
      } else if (action === "restart") {
        await api("/colab/restart-kernel", { method: "POST", body: { session } });
        toast("Kernel перезапущен.", "ok");
      } else if (action === "logs") {
        const result = await api("/colab/logs", { method: "POST", body: { session } });
        openHistoryModal(`Логи ${session}`, result.output || "Лог пуст.");
      } else if (action === "usage") {
        const result = await api("/colab/usage", { method: "POST", body: { session } });
        openHistoryModal("Colab usage", result.output || "Нет данных.");
      } else if (action === "notebook") {
        const result = await api(`/colab/notebook?session=${encodeURIComponent(session)}`);
        openHistoryModal("Colab Notebook", JSON.stringify(result.notebook || {}, null, 2));
      } else if (action === "stop") {
        if (!confirm(`Остановить Colab-сессию ${session}?`)) return;
        await api("/colab/stop", { method: "POST", body: { session } });
        toast("Сессия остановлена.", "ok");
      }
      await loadState();
    } catch (err) { toast(err.message, "err", 9000); }
  }

  async function startColabAuth() {
    ui.authDone = false;
    openModal("Авторизация Google", `<p class="muted">Проверяю CLI и запускаю официальный OAuth-процесс…</p><pre class="modal-pre" id="auth-log">Ожидание…</pre>`, [
      { label: "Закрыть", kind: "ghost", onClick: () => { closeModal(); } },
    ]);
    try {
      const snapshot = await api("/colab/auth/start", { method: "POST", timeout: 900000 });
      renderAuthSnapshot(snapshot);
      if (ui.authTimer) clearInterval(ui.authTimer);
      ui.authTimer = setInterval(updateAuthModalFromState, 2000);
    } catch (err) {
      $("#auth-log").textContent = err.message;
    }
  }

  function renderAuthSnapshot(snapshot) {
    if (!$("#modal-body")) return;
    const previousCode = document.getElementById("auth-code")?.value || "";
    const hadFocus = document.activeElement && document.activeElement.id === "auth-code";
    const status = snapshot?.status || "unknown";
    const url = snapshot?.url || "";
    const output = snapshot?.output || "";
    const done = status === "authenticated";
    const failed = status === "failed" || status === "timeout" || status === "cancelled";
    $("#modal-body").innerHTML = `
      <p class="muted">Статус: <strong>${esc(status)}</strong>${url ? "" : " · ожидаю ссылку от CLI…"}</p>
      ${url ? `<p>Откройте ссылку: <a href="${esc(safeUrl(url))}" target="_blank" rel="noopener noreferrer">${esc(url)}</a></p>` : ""}
      ${!done && !failed ? `<label>Одноразовый код Google<input id="auth-code" type="text" placeholder="Вставьте код" autocomplete="one-time-code" /></label>
        <div class="btn-row" style="margin-top:10px"><button class="btn primary sm" id="auth-code-submit">Отправить код</button></div>` : ""}
      <pre class="modal-pre" id="auth-log">${esc(output || "Ожидание вывода CLI…")}</pre>
      ${done ? `<div class="notice" style="margin-top:10px">Авторизация сохранена. Повторная авторизация не потребуется.</div>` : ""}
      ${failed ? `<div class="notice warn" style="margin-top:10px">${esc(snapshot?.error || "Авторизация не завершена.")}</div>` : ""}
    `;
    const codeInput = $("#auth-code");
    if (codeInput) {
      codeInput.value = previousCode;
      if (hadFocus) codeInput.focus();
    }
    const submit = $("#auth-code-submit");
    if (submit) {
      submit.addEventListener("click", async () => {
        const code = $("#auth-code").value.trim();
        if (!code) { toast("Введите код Google.", "warn"); return; }
        try {
          const snap = await api("/colab/auth/code", { method: "POST", body: { code }, timeout: 60000 });
          renderAuthSnapshot(snap);
        } catch (err) { toast(err.message, "err", 9000); }
      });
    }
    if (done && ui.authTimer && !ui.authDone) {
      ui.authDone = true;
      clearInterval(ui.authTimer);
      ui.authTimer = null;
      setTimeout(() => { ui.colabAuth = { authenticated: true, reason: "Авторизация сохранена." }; closeModal(); loadState(); }, 1200);
    }
  }

  function updateAuthModalFromState() {
    if (!ui.modalOpen || !ui.state) return;
    const snap = ui.state.colab?.active_auth;
    if (snap && $("#auth-log")) renderAuthSnapshot(snap);
  }

  async function importNotebook() {
    const runMode = $("#nb-mode").value;
    const fileInput = $("#nb-file");
    const file = fileInput.files && fileInput.files[0];
    try {
      let body;
      if (file) {
        const base64 = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ""));
          reader.onerror = () => reject(reader.error);
          reader.readAsDataURL(file);
        });
        body = { content_base64: base64, filename: file.name, run_mode: runMode };
      } else {
        const path = $("#nb-path").value.trim();
        if (!path) { toast("Укажите путь или выберите файл.", "warn"); return; }
        body = { path, run_mode: runMode };
      }
      const record = await api("/notebooks/import", { method: "POST", body });
      toast("Блокнот импортирован и проанализирован.", "ok");
      fileInput.value = "";
      $("#nb-path").value = "";
      ui.notebookOpen.add(record.id);
      await loadState();
    } catch (err) { toast(err.message, "err", 10000); }
  }

  async function chatTest() {
    const out = $("#chat-probe-output");
    const button = $("#overview-chat-test");
    out.hidden = false;
    out.classList.add("loading");
    out.textContent = "Отправляю тестовый запрос к активной модели…";
    if (button) {
      button.disabled = true;
      button.dataset.originalText = button.textContent;
      button.textContent = "⏳ Проверяю…";
    }
    try {
      const result = await api("/chat", { method: "POST", body: { messages: [{ role: "user", content: "Reply with the single word OK." }], max_tokens: 32, temperature: 0 }, timeout: 120000 });
      out.textContent = `${result.provider || ""} ${result.model || ""}\n${result.content || ""}`.trim();
      toast("Тестовый ответ получен.", "ok");
    } catch (err) {
      out.textContent = `Ошибка: ${err.message}`;
      toast(err.message, "err", 9000);
    } finally {
      out.classList.remove("loading");
      if (button) {
        button.disabled = false;
        button.textContent = button.dataset.originalText || "Проверить чат";
      }
    }
  }

  document.addEventListener("click", (event) => {
    const nav = event.target.closest("[data-view]");
    if (nav) {
      setView(nav.dataset.view);
      return;
    }
    const go = event.target.closest("[data-go]");
    if (go) {
      setView(go.dataset.go);
      return;
    }
    const actionEl = event.target.closest("[data-action]");
    if (!actionEl) return;
    const action = actionEl.dataset.action;
    if (action === "notebook-confirm") return;
    event.preventDefault();
    handleAction(action, actionEl).catch((err) => toast(err.message, "err", 8000));
  });

  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches("[data-quant-for]")) {
      ui.quantChoice[target.dataset.quantFor] = target.value;
      return;
    }
    if (target.matches("[data-action='notebook-confirm']")) {
      const id = target.dataset.id;
      if (target.checked) ui.notebookConfirm.add(id); else ui.notebookConfirm.delete(id);
      renderNotebooks();
    }
  });

  $("#modal-close").addEventListener("click", closeModal);
  $("#modal-backdrop").addEventListener("click", (event) => {
    if (event.target === $("#modal-backdrop")) closeModal();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && ui.modalOpen) closeModal();
  });
  $("#model-picker").addEventListener("change", async (event) => {
    const modelId = event.target.value;
    if (!modelId) return;
    try {
      const result = await api("/models/select", { method: "POST", body: { model_id: modelId } });
      toast(`Активная модель: ${result.model?.name || modelId}`, "ok");
      await loadState();
    } catch (err) {
      toast(err.message, "err", 9000);
      event.target.value = ui.state?.active_model?.id || "";
    }
  });
  $("#settings-jump").addEventListener("click", () => setView("settings"));
  $("#notifications-pill").addEventListener("click", () => {
    const events = (ui.state?.events || []).slice(0, 40).map((e) => `${fmtDate(e.at)}  [${e.level}]  ${e.message}`).join("\n");
    openHistoryModal("Уведомления и события", events || "Событий нет.");
  });
  $("#refresh-hardware").addEventListener("click", async () => {
    try { await api("/hardware?refresh=true"); await loadState(); toast("Профиль оборудования обновлён.", "ok"); }
    catch (err) { toast(err.message, "err"); }
  });
  $("#overview-chat-test").addEventListener("click", chatTest);
  $("#runtime-refresh").addEventListener("click", () => loadState());
  $("#install-runtime").addEventListener("click", async () => {
    try { const result = await api("/runtime/install", { method: "POST" }); toast(`Установка llama.cpp: job ${result.job.id}`, "info"); await loadState(); }
    catch (err) { toast(err.message, "err", 9000); }
  });
  const CUSTOM_PRESETS = {
    deepseek: { name: "DeepSeek", url: "https://api.deepseek.com/v1", model: "deepseek-chat" },
    openrouter: { name: "OpenRouter", url: "https://openrouter.ai/api/v1", model: "" },
    openai: { name: "OpenAI", url: "https://api.openai.com/v1", model: "" },
    ollama: { name: "Local Ollama", url: "http://127.0.0.1:11434/v1", model: "" },
    lmstudio: { name: "Local LM Studio", url: "http://127.0.0.1:1234/v1", model: "" },
  };
  $("#custom-preset").addEventListener("change", (event) => {
    const preset = CUSTOM_PRESETS[event.target.value];
    if (!preset) return;
    $("#custom-name").value = preset.name;
    $("#custom-url").value = preset.url;
    if (preset.model) $("#custom-model").value = preset.model;
  });
  $("#custom-add").addEventListener("click", async () => {
    const body = {
      name: $("#custom-name").value.trim(),
      base_url: $("#custom-url").value.trim(),
      model: $("#custom-model").value.trim(),
      api_key: $("#custom-key").value,
      context_window: Number($("#custom-context").value || 32768),
      max_tokens: Number($("#custom-max").value || 4096),
    };
    if (!body.name || !body.base_url || !body.model) {
      toast("Заполните название, Base URL и ID модели.", "warn");
      return;
    }
    try {
      const added = await api("/cloud/custom", { method: "POST", body });
      toast("Провайдер добавлен. Проверяю подключение…", "info");
      const test = await api(`/cloud/custom/${encodeURIComponent(added.provider.id)}/test`, { method: "POST" });
      toast(test.ok ? "Провайдер работает." : (test.error || "Тест не прошёл."), test.ok ? "ok" : "err", 9000);
      $("#custom-key").value = "";
      await loadState();
    } catch (err) { toast(err.message, "err", 10000); }
  });
  $("#cloud-refresh-catalog").addEventListener("click", async () => {
    try { const result = await api("/cloud/refresh", { method: "POST" }); toast(`Каталог обновлён (+${result.added || 0}).`, "ok"); await loadState(); }
    catch (err) { toast(err.message, "err", 9000); }
  });
  $("#colab-install").addEventListener("click", async () => {
    try { const result = await api("/colab/install", { method: "POST" }); toast(`Установка Colab CLI: job ${result.job.id}`, "info"); await loadState(); }
    catch (err) { toast(err.message, "err", 9000); }
  });
  $("#colab-login").addEventListener("click", startColabAuth);
  $("#colab-recover").addEventListener("click", async () => {
    try { const result = await api("/colab/recover", { method: "POST" }); toast(`Восстановление завершено: ${result.colab?.sessions?.length || 0} сессий.`, "ok"); await loadState(); }
    catch (err) { toast(err.message, "err", 9000); }
  });
  $("#colab-sessions-refresh").addEventListener("click", () => loadState());
  $("#nb-import").addEventListener("click", importNotebook);
  $("#stop-all-local").addEventListener("click", async () => {
    if (!confirm("Остановить все локальные серверы?")) return;
    try { await api("/local/stop-all", { method: "POST" }); toast("Все локальные серверы остановлены.", "ok"); await loadState(); }
    catch (err) { toast(err.message, "err"); }
  });
  $("#settings-save").addEventListener("click", () => saveSettings().catch((err) => toast(err.message, "err", 9000)));
  $("#save-token").addEventListener("click", () => {
    const value = $("#control-token").value.trim();
    if (value) localStorage.setItem("vortex.controlToken", value); else localStorage.removeItem("vortex.controlToken");
    toast("Токен сохранён в браузере.", "ok");
  });
  $("#clear-token").addEventListener("click", () => {
    localStorage.removeItem("vortex.controlToken");
    $("#control-token").value = "";
    toast("Токен удалён из браузера.", "ok");
  });

  loadState(false);
  setInterval(() => { if (!document.hidden) loadState(true); }, 2500);
})();
