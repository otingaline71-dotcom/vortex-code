async function fetchHealth() {
  try {
    const res = await fetch('/health');
    const data = await res.json();
    document.getElementById('port-pill').textContent = `Client Port :${data.client_port} Active`;
    updateColabUI(data.colab);
  } catch (e) {
    document.getElementById('port-pill').textContent = 'Client Port Offline';
  }
}

function updateColabUI(colab) {
  const pill = document.getElementById('colab-pill');
  const box = document.getElementById('colab-status-box');
  if (colab && colab.colab_tunnel_url) {
    pill.textContent = `Colab GPU: ${colab.model_name} (${colab.connected ? 'ONLINE' : 'UNREACHABLE'})`;
    pill.className = colab.connected ? 'pill pill-ok' : 'pill pill-warn';
    box.textContent = `Туннель: ${colab.colab_tunnel_url}\nМодель: ${colab.model_name}\nЗапросов: ${colab.total_requests}`;
  } else {
    pill.textContent = 'Colab GPU: Autonomous Fallback';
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
      <strong>📎 ${a.name}</strong> <small>[${a.kind} • ${a.size_bytes} B]</small><br/>
      <code>${a.path}</code>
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
        <span>⏱️ ${s.execution_time || 0}s | Файл: ${s.state?.open_file || 'n/a'}</span>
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
    <div class="traj-item" onclick="openTrajectory('${t.id}')">
      <strong>${t.id}.traj</strong> (${t.steps} шагов)<br/>
      <small>Режим: ${t.mode} • Статус: ${t.exit_status || 'n/a'}</small>
    </div>
  `).join('');
}

async function openTrajectory(id) {
  const res = await fetch(`/api/trajectories/${id}`);
  const data = await res.json();
  document.getElementById('run-summary-badge').textContent = `📂 Траектория: ${id}.traj`;
  renderTrajectory(data.trajectory || [], data.info || '', '');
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

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

fetchHealth();
refreshAttachments();
loadTrajectories();
