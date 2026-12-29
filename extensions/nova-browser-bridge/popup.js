import { extractDisplayHost } from './lib/protocol.js';

const STATUS_LABELS = {
  connected: '已连接',
  connecting: '连接中',
  reconnecting: '重连中',
  revoked: '已吊销',
  offline: '已离线',
  unpaired: '未配对',
};

const statusPill = document.getElementById('status-pill');
const statusLabel = document.getElementById('status-label');
const versionText = document.getElementById('version-text');
const errorBanner = document.getElementById('error-banner');
const pairSection = document.getElementById('pair-section');
const connectedSection = document.getElementById('connected-section');
const pairInput = document.getElementById('pair-input');
const serverInput = document.getElementById('server-input');
const labelInput = document.getElementById('label-input');
const pairBtn = document.getElementById('pair-btn');
const reconnectBtn = document.getElementById('reconnect-btn');
const disconnectBtn = document.getElementById('disconnect-btn');
const metaServer = document.getElementById('meta-server');
const metaLabel = document.getElementById('meta-label');
const tasksCount = document.getElementById('tasks-count');
const tasksEmpty = document.getElementById('tasks-empty');
const tasksList = document.getElementById('tasks-list');

function send(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(message, (res) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
      } else {
        resolve(res || { ok: false, error: '无响应' });
      }
    });
  });
}

function showError(msg) {
  const text = String(msg || '').trim();
  if (!text) {
    errorBanner.textContent = '';
    errorBanner.classList.add('hidden');
    return;
  }
  errorBanner.textContent = text;
  errorBanner.classList.remove('hidden');
}

function renderTasks(tasks) {
  const list = Array.isArray(tasks) ? tasks : [];
  tasksCount.textContent = String(list.length);
  tasksList.innerHTML = '';
  if (list.length === 0) {
    tasksEmpty.classList.remove('hidden');
    tasksList.classList.add('hidden');
    return;
  }
  tasksEmpty.classList.add('hidden');
  tasksList.classList.remove('hidden');
  for (const task of list) {
    const li = document.createElement('li');
    li.className = 'task-item';

    const meta = document.createElement('div');
    meta.className = 'task-meta';
    const host = document.createElement('span');
    host.className = 'task-host';
    host.textContent = extractDisplayHost(task.url) || task.title || 'AI 任务标签页';
    host.title = task.url || task.title || '';
    meta.appendChild(host);
    if (task.borrowed || task.paused) {
      const badges = document.createElement('div');
      badges.className = 'task-badges';
      if (task.borrowed) {
        const borrowedBadge = document.createElement('span');
        borrowedBadge.className = 'task-badge task-badge-borrowed';
        borrowedBadge.textContent = '借用中';
        badges.appendChild(borrowedBadge);
      }
      if (task.paused) {
        const pausedBadge = document.createElement('span');
        pausedBadge.className = 'task-badge';
        pausedBadge.textContent = '已暂停';
        badges.appendChild(pausedBadge);
      }
      meta.appendChild(badges);
    }

    const actions = document.createElement('div');
    actions.className = 'task-actions';

    const focusBtn = document.createElement('button');
    focusBtn.type = 'button';
    focusBtn.className = 'btn btn-outline btn-sm';
    focusBtn.textContent = '聚焦';
    focusBtn.addEventListener('click', async () => {
      const res = await send({ action: 'focus_task', sessionKey: task.session_key });
      if (!res.ok) showError(res.error);
      await refresh();
    });

    const toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'btn btn-outline btn-sm';
    toggleBtn.textContent = task.paused ? '继续' : '暂停';
    toggleBtn.addEventListener('click', async () => {
      const res = await send({
        action: task.paused ? 'resume_task' : 'pause_task',
        sessionKey: task.session_key,
      });
      if (!res.ok) showError(res.error);
      await refresh();
    });

    actions.append(focusBtn, toggleBtn);

    if (task.borrowed) {
      const returnBtn = document.createElement('button');
      returnBtn.type = 'button';
      returnBtn.className = 'btn btn-outline btn-sm';
      returnBtn.textContent = '归还';
      returnBtn.title = '仅解除控制并保留你原本打开的标签页';
      returnBtn.addEventListener('click', async () => {
        const res = await send({ action: 'return_task', sessionKey: task.session_key });
        if (!res.ok) showError(res.error);
        await refresh();
      });
      actions.appendChild(returnBtn);
    }

    const stopBtn = document.createElement('button');
    stopBtn.type = 'button';
    stopBtn.className = 'btn btn-danger-ghost btn-sm';
    stopBtn.textContent = '停止';
    stopBtn.title = task.borrowed ? '停止任务（借用的标签页会被保留，不会关闭）' : '停止并关闭 AI 标签页';
    stopBtn.addEventListener('click', async () => {
      const res = await send({ action: 'stop_task', sessionKey: task.session_key });
      if (!res.ok) showError(res.error);
      await refresh();
    });

    actions.appendChild(stopBtn);
    li.append(meta, actions);
    tasksList.appendChild(li);
  }
}

function renderState(state) {
  const status = state.status || 'unpaired';
  statusPill.className = `status-pill status-${status}`;
  statusLabel.textContent = STATUS_LABELS[status] || status;
  if (state.extensionVersion) {
    versionText.textContent = `v${state.extensionVersion}`;
  }
  if (state.paired && status !== 'revoked') {
    pairSection.classList.add('hidden');
    connectedSection.classList.remove('hidden');
    metaServer.textContent = state.serverOrigin || '-';
    metaServer.title = state.serverOrigin || '';
    metaLabel.textContent = state.label || state.deviceId || '本机 Chrome';
    renderTasks(state.tasks);
  } else {
    connectedSection.classList.add('hidden');
    pairSection.classList.remove('hidden');
  }
  showError(state.lastError || '');
}

async function refresh() {
  const res = await send({ action: 'get_state' });
  if (!res.ok) {
    showError(res.error);
    return;
  }
  renderState(res);
}

pairBtn.addEventListener('click', async () => {
  showError('');
  pairBtn.disabled = true;
  pairBtn.textContent = '配对中…';
  try {
    const res = await send({
      action: 'pair',
      input: pairInput.value,
      serverOrigin: serverInput.value,
      label: labelInput.value,
    });
    if (!res.ok) {
      showError(res.error);
      return;
    }
    pairInput.value = '';
    await refresh();
  } finally {
    pairBtn.disabled = false;
    pairBtn.textContent = '配对并连接';
  }
});

reconnectBtn.addEventListener('click', async () => {
  showError('');
  reconnectBtn.disabled = true;
  try {
    const res = await send({ action: 'reconnect' });
    if (!res.ok) showError(res.error);
    setTimeout(() => { void refresh(); }, 250);
  } finally {
    reconnectBtn.disabled = false;
  }
});

disconnectBtn.addEventListener('click', async () => {
  showError('');
  disconnectBtn.disabled = true;
  try {
    const res = await send({ action: 'disconnect' });
    if (!res.ok) showError(res.error);
    await refresh();
  } finally {
    disconnectBtn.disabled = false;
  }
});

void refresh();
setInterval(() => {
  void refresh();
}, 2000);
