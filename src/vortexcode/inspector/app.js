let livePollingEnabled = true;
let livePollTimer = null;
let lastTraceEventId = 0;

function switchTab(tabName, btnEl) {
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  const target = document.getElementById(`tab-${tabName}`);
  if (target) target.classList.add('active');
  if (btnEl) btnEl.classList.add('active');
  refreshTabData(tabName);
}

function getActiveTab() {
  const active = document.querySelector('.tab-panel.active');
  return active ? active.id.replace('tab-', '') : 'runner';
}

function toggleLivePolling(enabled) {
  livePollingEnabled = Boolean(enabled);
  if (livePollingEnabled) {
    startLivePolling();
  } else if (livePollTimer) {
    clearInterval(livePollTimer);
    livePollTimer = null;
  }
}

function startLivePolling() {
  if (livePollTimer) clearInterval(livePollTimer);
  livePollTimer = setInterval(() => {
    if (!livePollingEnabled) return;
    fetchHealth();
    const tab = getActiveTab();
    if (tab !== 'runner') refreshTabData(tab);
  }, 2500);
}

function refreshTabData(tabName) {
  if (tabName === 'harness') refreshHarnessTelemetry();
  else if (tabName === 'orchestrator') refreshOrchestrator();
  else if (tabName === 'router') refreshRouterStatus();
  else if (tabName === 'memory') refreshMemoryState();
  else if (tabName === 'plugins') {
    refreshPlugins();
    refreshProjectProfile();
    refreshReachDoctor();
  }
}

async function fetchHealth() {
  try {
    const res = await fetch('/health');
    const data = await res.json();
    document.getElementById('port-pill').textContent = `Client Port :${data.client_port} Active`;
    if (data.router_summary) {
      document.getElementById('router-pill').textContent = data.router_summary;
    }
    updateColabUI(data.colab);
  } catch (e) {
    document.getElementById('port-pill').textContent = 'Client Port Offline';
  }
}

function updateColabUI(colab) {
  const pill = document.getElementById('colab-pill');
  const box = document.getElementById('colab-status-box');
  if (colab && colab.colab_tunnel_url && !['auto', 'free', 'pool'].includes(String(colab.colab_tunnel_url).toLowerCase())) {
    pill.textContent = `Colab GPU: ${colab.model_name} (${colab.connected ? 'ONLINE' : 'UNREACHABLE'})`;
    pill.className = colab.connected ? 'pill pill-ok' : 'pill pill-warn';
    box.textContent = `Туннель: ${colab.colab_tunnel_url}\nМодель: ${colab.model_name}\nЗапросов: ${colab.total_requests}`;
  } else {
    pill.textContent = 'Colab GPU: Free Pool Fallback';
    pill.className = 'pill pill-warn';
  }
}

async function registerColab() {
  const url = document.getElementById('colab-url-input').value.trim();
  const model = document.getElementById('colab-model-input').value.trim() || 'qwen2.5-coder:7b';
  if (!url) return alert('Введите URL туннеля Google Colab или локального Ollama');
  const res = await fetch('/api/colab/register', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({tunnel_url: url, model_name: model, backend: 'colab-gpu'})
  });
  const data = await res.json();
  updateColabUI(data);
}

async function pingColab() {
  const res = await fetch('/api/colab/ping', {method: 'POST'});
  const data = await res.json();
  updateColabUI(data);
}

async function refreshAttachments() {
  const res = await fetch('/api/attachments');
  const data = await res.json();
  const box = document.getElementById('attachments-list');
  if (!data.attachments || data.attachments.length === 0) {
    box.innerHTML = 'Нет прикрепленных файлов';
    return;
  }
  box.innerHTML = data.attachments.map(a => `
    <div class="att-item">
      <strong>📎 ${escapeHtml(a.name)}</strong> <small>[${escapeHtml(a.kind)} • ${Number(a.size_bytes || 0)} B]</small><br/>
      <code>${escapeHtml(a.path)}</code>
    </div>
  `).join('');
}

async function attachByPath() {
  const val = document.getElementById('attach-path-input').value.trim();
  if (!val) return;
  const res = await fetch('/api/attachments/add', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({path_or_url: val})
  });
  if (!res.ok) {
    const err = await res.json();
    alert('Ошибка прикрепления: ' + (err.detail || 'неизвестная ошибка'));
  } else {
    document.getElementById('attach-path-input').value = '';
    refreshAttachments();
  }
}

async function uploadFiles(files) {
  for (const file of files) {
    const reader = new FileReader();
    reader.onload = async () => {
      await fetch('/api/attachments/add', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filename: file.name, base64_content: reader.result})
      });
      refreshAttachments();
    };
    reader.readAsDataURL(file);
  }
}

async function clearAttachments() {
  await fetch('/api/attachments', {method: 'DELETE'});
  refreshAttachments();
}

async function runAciCmd(preset) {
  const input = document.getElementById('aci-cmd-input');
  const cmd = preset || input.value.trim();
  if (!cmd) return;
  input.value = cmd;
  const outBox = document.getElementById('aci-output');
  outBox.textContent = `Выполнение: ${cmd} ...`;
  const ws = document.getElementById('workspace-input').value.trim() || null;
  const res = await fetch('/api/aci/exec', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({command: cmd, workspace_dir: ws})
  });
  const data = await res.json();
  const st = data.state || {};
  outBox.textContent = `${data.observation || '(команда выполнена без вывода)'}\n\n(Open file: ${st.open_file || 'n/a'})\n(Current directory: ${st.working_dir || '.'})\nvortex-$`;
}

async function runAgentTask() {
  const prompt = document.getElementById('task-prompt').value.trim();
  if (!prompt) return alert('Введите описание задачи!');
  const mode = document.getElementById('agent-mode').value;
  const ws = document.getElementById('workspace-input').value.trim() || null;
  const maxSteps = parseInt(document.getElementById('max-steps-input').value || '12', 10);
  const colabUrl = document.getElementById('colab-url-input').value.trim() || null;
  const modelName = document.getElementById('colab-model-input').value.trim() || null;

  const badge = document.getElementById('run-summary-badge');
  const btn = document.getElementById('run-btn');
  badge.textContent = '⏳ Выполняется...';
  btn.disabled = true;

  try {
    const res = await fetch('/api/agent/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        prompt,
        mode,
        workspace_dir: ws,
        max_steps: maxSteps,
        colab_url: colabUrl,
        model_name: modelName
      })
    });
    const data = await res.json();
    badge.textContent = `✅ Статус: ${data.info?.exit_status || 'done'} (${(data.trajectory || []).length} шагов)`;
    renderTrajectory(data.trajectory || [], data.info || {}, data.diff || '');
    loadTrajectories();
    refreshHarnessTelemetry();
  } catch (e) {
    badge.textContent = '❌ Ошибка';
  } finally {
    btn.disabled = false;
  }
}

function renderTrajectory(steps, info, diff) {
  const container = document.getElementById('trajectory-steps');
  if (!steps.length) {
    container.innerHTML = '<div class="empty-hint">Нет шагов в траектории.</div>';
    return;
  }
  let html = steps.map((s, idx) => `
    <div class="step-card">
      <div class="step-header">
        <span>Шаг #${idx + 1}</span>
        <span>⏱️ ${Number(s.execution_time || 0)}s | Файл: ${escapeHtml(s.state?.open_file || 'n/a')}</span>
      </div>
      <div class="step-thought">💬 <strong>DISCUSSION:</strong>\n${escapeHtml(s.thought || '')}</div>
      <div class="step-action">⚡ <strong>ACTION:</strong> <code>${escapeHtml(s.action || '')}</code></div>
      <div class="step-obs">${escapeHtml(s.observation || '(без вывода)')}</div>
    </div>
  `).join('');

  if (diff) {
    html += `
      <div class="step-card">
        <div class="step-header"><span>📝 Unified Diff Patch</span></div>
        <div class="step-obs">${escapeHtml(diff)}</div>
      </div>
    `;
  }
  container.innerHTML = html;
}

async function loadTrajectories() {
  const res = await fetch('/api/trajectories');
  const data = await res.json();
  const list = document.getElementById('traj-list');
  if (!data.trajectories || !data.trajectories.length) {
    list.innerHTML = '<div class="empty-hint">Пока нет сохраненных .traj</div>';
    return;
  }
  list.innerHTML = data.trajectories.map(t => `
    <div class="traj-item" onclick="openTrajectory('${escapeHtml(t.id)}')">
      <strong>${escapeHtml(t.id)}.traj</strong> (${Number(t.steps || 0)} шагов)<br/>
      <small>Режим: ${escapeHtml(t.mode)} • Статус: ${escapeHtml(t.exit_status || 'n/a')}</small>
    </div>
  `).join('');
}

async function openTrajectory(id) {
  const res = await fetch(`/api/trajectories/${encodeURIComponent(id)}`);
  const data = await res.json();
  document.getElementById('run-summary-badge').textContent = `📂 Траектория: ${id}.traj`;
  renderTrajectory(data.trajectory || [], data.info || {}, '');
}

function quickDemo(kind) {
  if (kind === 'cyber') {
    document.getElementById('agent-mode').value = 'cybersec';
    document.getElementById('task-prompt').value = 'Проведи кибербез-разведку рабочей директории: запусти vuln_scan и flag_scan, проверь прикрепления и отправь итоговый отчет.';
  } else {
    document.getElementById('agent-mode').value = 'swe';
    document.getElementById('task-prompt').value = 'Изучи структуру проекта с помощью find_file и проверь прикрепленные файлы.';
  }
  runAgentTask();
}

// -------------------------------------------------------------------------
// Execution Harness & Trace Telemetry
// -------------------------------------------------------------------------
async function refreshHarnessTelemetry() {
  try {
    const [stRes, liveRes] = await Promise.all([
      fetch('/api/harness/status'),
      fetch('/api/harness/live?limit=60')
    ]);
    const st = await stRes.json();
    const live = await liveRes.json();

    const pill = document.getElementById('harness-pill');
    const rep = st.last_report;
    if (rep) {
      pill.textContent = rep.passed ? 'Harness: Verified ✅' : 'Harness: Issues ❌';
      pill.className = rep.passed ? 'pill pill-ok' : 'pill pill-err';
    }

    document.getElementById('harness-summary-grid').innerHTML = `
      <div class="metric-box"><div class="metric-label">Изоляция</div><div class="metric-val">${escapeHtml(st.isolation_mode || 'snapshot')}</div></div>
      <div class="metric-box"><div class="metric-label">Auto-Lint</div><div class="metric-val">${st.auto_lint ? 'ON' : 'OFF'}</div></div>
      <div class="metric-box"><div class="metric-label">Auto-Test</div><div class="metric-val">${st.auto_test ? 'ON' : 'OFF'}</div></div>
      <div class="metric-box"><div class="metric-label">Всего запусков</div><div class="metric-val">${(st.runs || []).length}</div></div>
      <div class="metric-box"><div class="metric-label">Последний вердикт</div><div class="metric-val">${rep ? (rep.passed ? '✅ PASS' : '❌ FAIL') : '—'}</div></div>
    `;

    const checksBox = document.getElementById('harness-checks-box');
    if (rep && rep.checks && rep.checks.length) {
      checksBox.innerHTML = rep.checks.map(c =>
        `<div>${c.passed ? '✅' : '❌'} <strong>[${escapeHtml(c.kind.toUpperCase())}] ${escapeHtml(c.name)}</strong> (${Number(c.duration_ms || 0).toFixed(0)}ms): ${escapeHtml((c.output || '').slice(0, 180))}</div>`
      ).join('');
    } else {
      checksBox.textContent = 'Нажмите «Проверить проект» для запуска AST-линтинга и тестов через ExecutionHarness.';
    }

    const events = live.events || [];
    lastTraceEventId = live.last_event_id || lastTraceEventId;
    document.getElementById('trace-count-badge').textContent = `${events.length} событий`;
    const feed = document.getElementById('harness-trace-feed');
    if (!events.length) {
      feed.innerHTML = '<div class="empty-hint">События трассировки пока отсутствуют.</div>';
      return;
    }
    feed.innerHTML = events.slice().reverse().map(ev => `
      <div class="step-card ${ev.status === 'error' ? 'status-error' : ''}">
        <div class="step-header">
          <span>#${Number(ev.event_id)} [${escapeHtml(ev.phase)}] • ${escapeHtml(ev.agent_role)}</span>
          <span>${escapeHtml(ev.iso_time || '')} | ${Number(ev.duration_ms || 0).toFixed(1)}ms | ${escapeHtml(ev.status)}</span>
        </div>
        ${ev.command ? `<div class="step-action"><code>${escapeHtml(ev.command)}</code></div>` : ''}
        <div class="step-obs">${escapeHtml(ev.error_excerpt || ev.detail || 'ok')}</div>
      </div>
    `).join('');
  } catch (e) {
    // ignore transient poll errors
  }
  refreshInheritanceLineage();
}

async function refreshInheritanceLineage() {
  try {
    const fileVal = (document.getElementById('lineage-file-input')?.value || '').trim();
    const qs = fileVal ? `?file=${encodeURIComponent(fileVal)}` : '';
    const res = await fetch(`/api/harness/lineage${qs}`);
    const data = await res.json();
    const feed = document.getElementById('harness-lineage-feed');
    if (!feed) return;
    const rows = data.lineage || [];
    if (!rows.length) {
      feed.innerHTML = '<div class="empty-hint">Пока нет сохранённых поколений наследования.</div>';
      return;
    }
    feed.innerHTML = rows.slice(0, 12).map(e => `
      <div class="step-card">
        <div class="step-header">
          <span>🧬 gen #${Number(e.generation || 1)} [${escapeHtml(e.kind || 'inherited')}] — ${escapeHtml(String(e.file_path || '').split('/').pop() || '')}</span>
          <span>${escapeHtml(e.timestamp || '')} | hash ${escapeHtml(e.child_hash || '')}</span>
        </div>
        <div class="step-obs">Унаследовано: ${escapeHtml((e.inherited_symbols || []).join(', ') || '—')}
Переопределено: ${escapeHtml((e.overridden_symbols || []).join(', ') || '—')}
Добавлено: ${escapeHtml((e.added_symbols || []).join(', ') || '—')}
Авто-исправления: ${escapeHtml((e.repairs_applied || []).join('; ') || 'нет')}</div>
      </div>
    `).join('');
  } catch (e) {
    // ignore transient poll errors
  }
}

async function triggerInheritRepair() {
  const filePath = (document.getElementById('lineage-file-input')?.value || '').trim() || null;
  const res = await fetch('/api/harness/inherit_repair', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({file_path: filePath})
  });
  const data = await res.json();
  if (!res.ok) {
    alert('Ошибка Self-Repair: ' + (data.detail || 'не указан файл'));
    return;
  }
  alert(`Self-Repair: ${data.passed ? '✅ PASSED' : '❌ FAILED'}\nИсправления: ${(data.repairs_applied || []).join('; ') || 'нет'}`);
  refreshInheritanceLineage();
}

async function triggerInheritRollback() {
  const filePath = (document.getElementById('lineage-file-input')?.value || '').trim();
  if (!filePath) return alert('Укажите путь к файлу для отката к родителю!');
  const res = await fetch('/api/harness/inherit_rollback', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({file_path: filePath})
  });
  const data = await res.json();
  alert(data.message || 'Откат выполнен');
  refreshInheritanceLineage();
}

async function triggerHarnessVerify() {
  const ws = document.getElementById('workspace-input').value.trim() || null;
  document.getElementById('harness-checks-box').textContent = '⏳ Выполнение линтеров и тестов...';
  await fetch('/api/harness/verify', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({workspace_dir: ws, run_tests: true})
  });
  refreshHarnessTelemetry();
}

async function triggerHarnessRollback() {
  const res = await fetch('/api/harness/rollback', {method: 'POST'});
  const data = await res.json();
  alert(data.message || 'Rollback finished');
  refreshHarnessTelemetry();
}

// -------------------------------------------------------------------------
// Multi-Agent Subagents & Blackboard
// -------------------------------------------------------------------------
async function refreshOrchestrator() {
  const res = await fetch('/api/orchestrator/status');
  const data = await res.json();
  const statusMap = {};
  (data.roles || []).forEach(r => { statusMap[r.role] = r; });

  document.getElementById('roles-grid').innerHTML = (data.roles_spec || []).map(r => {
    const st = statusMap[r.name] || {};
    const state = st.state || 'idle';
    const badgeCls = state === 'running' ? 'pill-warn' : 'pill-ok';
    return `
      <div class="mini-card">
        <div class="mini-card-head">
          <span>🤖 ${escapeHtml(r.name)}</span>
          <span class="pill ${badgeCls}">${escapeHtml(state)}</span>
        </div>
        <div style="font-size:12px;color:#94a3b8;margin-top:4px">${escapeHtml(r.title)} • ${r.read_only ? 'READ-ONLY' : 'READ/WRITE'}</div>
        <div style="font-size:11.5px;color:#cbd5e1;margin-top:4px">${escapeHtml(r.description)}</div>
      </div>
    `;
  }).join('');

  const findings = data.findings || [];
  const feed = document.getElementById('blackboard-feed');
  if (!findings.length) {
    feed.innerHTML = '<div class="empty-hint">Blackboard пока пуст — делегируйте задачу роли или запустите пайплайн.</div>';
    return;
  }
  feed.innerHTML = findings.map(f => `
    <div class="step-card">
      <div class="step-header">
        <span>[${escapeHtml(f.role)}] ${escapeHtml(f.title)}</span>
        <span>${escapeHtml(f.time || '')} | ${escapeHtml(f.status || 'ok')}</span>
      </div>
      <div class="step-obs">${escapeHtml(f.summary || '')}</div>
    </div>
  `).join('');
}

async function delegateSubagent() {
  const role = document.getElementById('orch-role-select').value;
  const task = document.getElementById('orch-task-input').value.trim() || 'Проверить текущий workspace';
  await fetch('/api/orchestrator/delegate', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({role, task, use_llm: false})
  });
  refreshOrchestrator();
}

async function runOrchestratorPipeline() {
  const pipeline = document.getElementById('orch-pipeline-select').value;
  const task = document.getElementById('orch-task-input').value.trim() || 'Комплексная проверка и ревью проекта';
  await fetch('/api/orchestrator/pipeline', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({pipeline, task, use_llm: false})
  });
  refreshOrchestrator();
}

// -------------------------------------------------------------------------
// OmniRoute / freellmapi Router Pool
// -------------------------------------------------------------------------
async function refreshRouterStatus() {
  const res = await fetch('/api/router/status');
  const data = await res.json();
  document.getElementById('router-strategy-select').value = data.strategy || 'priority';

  document.getElementById('router-metrics').innerHTML = `
    <div class="metric-box"><div class="metric-label">Стратегия</div><div class="metric-val">${escapeHtml(data.strategy || 'priority')}</div></div>
    <div class="metric-box"><div class="metric-label">Активных узлов</div><div class="metric-val">${Number(data.active_nodes || 0)} / ${Number(data.total_nodes || 0)}</div></div>
    <div class="metric-box"><div class="metric-label">Cooldown / Open</div><div class="metric-val">${Number(data.cooldown_nodes || 0)}</div></div>
    <div class="metric-box"><div class="metric-label">Proxy запросов</div><div class="metric-val">${Number(data.proxy_requests || 0)}</div></div>
  `;

  const tbody = document.getElementById('router-nodes-body');
  tbody.innerHTML = (data.nodes || []).map(n => `
    <tr>
      <td>T${Number(n.tier || 3)}</td>
      <td><code>${escapeHtml(n.id)}</code><br/><small>${escapeHtml(n.model)}</small></td>
      <td>${escapeHtml(n.provider)}</td>
      <td><span class="pill ${n.status === 'active' ? 'pill-ok' : (n.status === 'needs_key' ? 'pill-info' : 'pill-warn')}">${escapeHtml(n.status)} / ${escapeHtml(n.circuit_state || 'closed')}</span></td>
      <td>${Number(n.health_score || 0)}%</td>
      <td>${n.avg_latency_ms ? `${Number(n.avg_latency_ms).toFixed(0)}ms` : '—'}</td>
      <td>${Number(n.ok || 0)} / ${Number(n.fail || 0)}</td>
      <td><button class="btn btn-sm ${n.selected ? 'btn-accent' : 'btn-secondary'}" onclick="selectRouterModel('${escapeHtml(n.id)}')">${n.selected ? '★ Выбрана' : 'Выбрать'}</button></td>
    </tr>
  `).join('');

  const fLog = data.failover_log || [];
  document.getElementById('router-failover-log').textContent = fLog.length
    ? fLog.map(x => `[${x.time}] ${x.from} -> ${x.to} (${x.reason})`).join('\n')
    : 'Переключений пока не зафиксировано.';
}

async function changeRouterStrategy(strategy) {
  await fetch('/api/router/strategy', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({strategy})
  });
  refreshRouterStatus();
}

async function selectRouterModel(model) {
  await fetch('/api/router/select', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({model})
  });
  refreshRouterStatus();
}

async function refreshRouterCatalog() {
  const res = await fetch('/api/router/refresh', {method: 'POST'});
  const data = await res.json();
  alert(`Каталог обновлён: добавлено ${data.added || 0}, всего узлов ${data.total_nodes || 0}`);
  refreshRouterStatus();
}

async function resetRouterCooldowns() {
  await fetch('/api/router/reset', {method: 'POST'});
  refreshRouterStatus();
}

async function saveRouterApiKey() {
  const provider = document.getElementById('router-key-provider').value;
  const apiKey = document.getElementById('router-key-value').value.trim();
  if (!apiKey) return alert('Введите API-ключ');
  const res = await fetch('/api/router/apikey', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({provider, api_key: apiKey, append: false})
  });
  const data = await res.json();
  document.getElementById('router-key-value').value = '';
  alert(data.message || 'Ключ сохранён');
  refreshRouterStatus();
}

// -------------------------------------------------------------------------
// Persistent SQLite FTS5 Memory & File Change Graph
// -------------------------------------------------------------------------
async function refreshMemoryState() {
  const res = await fetch('/api/memory/state');
  const data = await res.json();
  const p = data.persistent || {};
  const cnt = p.counts || {};

  document.getElementById('memory-metrics').innerHTML = `
    <div class="metric-box"><div class="metric-label">Чат</div><div class="metric-val">#${Number(data.chat_num || 1)} (${Number(data.turns || 0)} ходов)</div></div>
    <div class="metric-box"><div class="metric-label">Наблюдения (FTS5)</div><div class="metric-val">${Number(cnt.observations || 0)}</div></div>
    <div class="metric-box"><div class="metric-label">Решения</div><div class="metric-val">${Number(cnt.decisions || 0)}</div></div>
    <div class="metric-box"><div class="metric-label">Изменения файлов</div><div class="metric-val">${Number(cnt.file_changes || 0)}</div></div>
    <div class="metric-box"><div class="metric-label">Связи графа</div><div class="metric-val">${Number(cnt.graph_edges || 0)}</div></div>
  `;

  const obs = p.recent_observations || [];
  if (!document.getElementById('memory-search-input').value.trim()) {
    renderMemoryItems(obs);
  }
  renderFileGraph(p.file_graph || {nodes: [], edges: []});
}

function renderMemoryItems(items) {
  const box = document.getElementById('memory-search-results');
  if (!items || !items.length) {
    box.innerHTML = '<div class="empty-hint">Нет записей в SQLite памяти.</div>';
    return;
  }
  box.innerHTML = items.map(it => `
    <div class="step-card">
      <div class="step-header">
        <span>[${escapeHtml(it.kind || 'obs')}] ${escapeHtml(it.title || '')}</span>
        <span>${(it.files || []).map(f => escapeHtml(f)).join(', ')}</span>
      </div>
      <div class="step-obs">${escapeHtml(it.content || '')}</div>
    </div>
  `).join('');
}

async function searchPersistentMemory() {
  const q = document.getElementById('memory-search-input').value.trim();
  const res = await fetch(`/api/memory/search?q=${encodeURIComponent(q)}`);
  const data = await res.json();
  renderMemoryItems(data.results || []);
}

async function compressMemorySession() {
  const res = await fetch('/api/memory/compress', {method: 'POST'});
  const data = await res.json();
  alert('Сессия сжата:\n' + (data.summary || ''));
  refreshMemoryState();
}

function renderFileGraph(graph) {
  const nodes = graph.nodes || [];
  const edges = graph.edges || [];
  const svgBox = document.getElementById('file-graph-svg');
  const edgesBox = document.getElementById('file-graph-edges');
  if (!nodes.length) {
    svgBox.innerHTML = '<div class="empty-hint">Граф изменений файлов пока пуст — отредактируйте файлы через агента или ACI.</div>';
    edgesBox.textContent = '';
    return;
  }
  const visible = nodes.slice(0, 10);
  const w = Math.max(620, visible.length * 145);
  const pos = {};
  const circles = visible.map((n, idx) => {
    const x = 80 + idx * 135;
    const y = idx % 2 === 0 ? 55 : 120;
    pos[n.id] = {x, y};
    const label = escapeHtml((n.path || '').split('/').pop() || n.id);
    return `
      <g>
        <rect x="${x - 58}" y="${y - 20}" width="116" height="40" rx="8" fill="#132238" stroke="#38bdf8" stroke-width="1.5"/>
        <text x="${x}" y="${y - 2}" fill="#e2e8f0" font-size="11" text-anchor="middle">${label}</text>
        <text x="${x}" y="${y + 12}" fill="#7dd3fc" font-size="9.5" text-anchor="middle">edits: ${Number(n.changes || 1)}</text>
      </g>
    `;
  }).join('');

  const lines = edges.map(e => {
    const a = pos[e.source];
    const b = pos[e.target];
    if (!a || !b) return '';
    return `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#10b981" stroke-width="1.5" stroke-dasharray="${e.relation === 'imports' ? '0' : '4 3'}" />`;
  }).join('');

  svgBox.innerHTML = `<svg width="${w}" height="175" viewBox="0 0 ${w} 175">${lines}${circles}</svg>`;
  edgesBox.textContent = edges.length
    ? edges.map(e => `${e.source} --[${e.relation} x${e.weight}]--> ${e.target}`).join('\n')
    : 'Межфайловые связи появятся после редактирования связанных модулей.';
}

// -------------------------------------------------------------------------
// Plugins, Project Setup & Agent-Reach
// -------------------------------------------------------------------------
async function refreshPlugins() {
  const res = await fetch('/api/plugins');
  const data = await res.json();
  document.getElementById('plugins-list').innerHTML = (data.plugins || []).map(p => `
    <div class="mini-card">
      <div class="mini-card-head">
        <span>🧩 ${escapeHtml(p.title)}</span>
        <button class="btn btn-sm ${p.enabled ? 'btn-accent' : 'btn-danger'}" onclick="togglePlugin('${escapeHtml(p.name)}', ${!p.enabled})">
          ${p.enabled ? 'ON' : 'OFF'}
        </button>
      </div>
      <div style="font-size:11px;color:#7dd3fc;margin-top:4px">${escapeHtml(p.source_reference)}</div>
      <div style="font-size:11.5px;color:#94a3b8;margin-top:4px">${escapeHtml(p.description)}</div>
    </div>
  `).join('');
}

async function togglePlugin(name, enabled) {
  await fetch(`/api/plugins/${encodeURIComponent(name)}/toggle`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({enabled})
  });
  refreshPlugins();
}

async function refreshProjectProfile() {
  const res = await fetch('/api/project/profile');
  const p = await res.json();
  document.getElementById('project-profile-box').textContent =
    `Проект: ${p.project_name}\nЯзыки: ${(p.languages || []).join(', ')}\n` +
    `Фреймворки: ${(p.frameworks || []).join(', ') || 'none'}\n` +
    `Тесты: ${(p.test_runners || []).join(', ') || 'none'} | Линтеры: ${(p.linters || []).join(', ') || 'none'}\n` +
    `Git: ${p.has_git} | Docker: ${p.has_docker} | CI: ${p.has_ci}`;
}

async function applyProjectSetup() {
  const res = await fetch('/api/project/setup', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({overwrite: false})
  });
  const data = await res.json();
  alert(`Создано: ${(data.written || []).join(', ') || 'нет новых'}\nПропущено: ${(data.skipped || []).join(', ')}`);
}

async function refreshReachDoctor() {
  const res = await fetch('/api/reach/doctor');
  const data = await res.json();
  const lines = (data.channels || []).map(c => `${c.channel}: ${c.status} (${c.backend})`);
  document.getElementById('reach-output').textContent = lines.join('\n');
}

async function runReachRead() {
  const val = document.getElementById('reach-url-input').value.trim();
  if (!val) return alert('Введите URL');
  document.getElementById('reach-output').textContent = '⏳ Чтение и очистка в Markdown...';
  const res = await fetch('/api/reach/read', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({url: val})
  });
  const data = await res.json();
  document.getElementById('reach-output').textContent = `[Backend: ${data.backend}]\n\n${data.markdown || ''}`;
}

async function runReachSearch() {
  const val = document.getElementById('reach-url-input').value.trim();
  if (!val) return alert('Введите поисковый запрос');
  document.getElementById('reach-output').textContent = '⏳ Поиск в сети...';
  const res = await fetch('/api/reach/search', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({query: val})
  });
  const data = await res.json();
  document.getElementById('reach-output').textContent = `[Backend: ${data.backend}]\n\n${data.markdown || ''}`;
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

fetchHealth();
refreshAttachments();
loadTrajectories();
refreshHarnessTelemetry();
startLivePolling();
