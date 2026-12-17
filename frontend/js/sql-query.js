import { authFetch } from './auth.js';

const $ = id => document.getElementById(id);
const state = { messages: [], catalogLoaded: false };

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
}

async function request(url, options = {}) {
  const response = await authFetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Error ${response.status}`);
  return data;
}

function showNotice(message = '') { $('chatNotice').textContent = message; }

function queriesFor(message) {
  if (message?.role !== 'assistant') return [];
  if (message.queries?.length) return message.queries;
  return message.sql ? [{ sql: message.sql }] : [];
}

function renderMessages() {
  const host = $('messages');
  if (!state.messages.length) {
    host.innerHTML = '';
    return;
  }
  host.innerHTML = state.messages.map((message, index) => {
    const role = message.role === 'user' ? 'user' : 'assistant';
    const sql = queriesFor(message).map((query, position) => `
      <div class="sql-result">
        <div class="sql-result-head">
          <span>${escapeHtml(query.title || 'Consulta SQL')}</span>
          <button class="sql-button secondary sql-copy" type="button" data-copy="${index}" data-query="${position}">Copiar SELECT</button>
        </div>
        <pre>${escapeHtml(query.sql)}</pre>
      </div>`).join('');
    const assumptions = message.assumptions?.length ? `<ul class="sql-assumptions">${message.assumptions.map(item => `<li>${escapeHtml(item)}</li>`).join('')}</ul>` : '';
    const label = message.status === 'partial' ? 'Resultado parcial' : message.status === 'ready' ? 'SQL para revisar' : 'Asistente QA';
    return `<article class="sql-message" data-role="${role}"><strong>${role === 'user' ? 'Vos' : label}</strong><p>${escapeHtml(message.content)}</p>${sql}${assumptions}</article>`;
  }).join('');
  host.querySelectorAll('[data-copy]').forEach(button => button.addEventListener('click', async () => {
    const sql = queriesFor(state.messages[Number(button.dataset.copy)])[Number(button.dataset.query)]?.sql;
    if (!sql) return;
    try { await navigator.clipboard.writeText(sql); button.textContent = 'Copiado'; }
    catch {
      const range = document.createRange();
      range.selectNodeContents(button.closest('.sql-result').querySelector('pre'));
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      button.textContent = 'Seleccionado';
    }
    setTimeout(() => { button.textContent = 'Copiar SELECT'; }, 1800);
  }));
}

async function loadCatalogStatus() {
  const data = await request('/api/sql-assistant/status');
  state.catalogLoaded = Boolean(data.loaded);
  if (!state.catalogLoaded) showNotice('No se pudo cargar el catálogo.');
}

async function loadConversation() {
  const data = await request('/api/sql-assistant/conversation');
  state.messages = data.thread.messages || [];
  renderMessages();
}

async function loadKnowledge() {
  const data = await request('/api/sql-assistant/knowledge');
  const list = $('knowledgeList');
  const items = data.items || [];
  list.innerHTML = items.length ? items.map(item => `
    <article class="sql-knowledge-item" data-id="${escapeHtml(item.id)}">
      <div><h3>${escapeHtml(item.term)}</h3><p>${escapeHtml(item.definition)}</p></div>
      <div class="sql-knowledge-actions"><button class="sql-button secondary" type="button" data-edit>Editar</button><button class="sql-button secondary" type="button" data-delete>Eliminar</button></div>
    </article>`).join('') : '<div class="sql-empty">Todavía no hay definiciones compartidas.</div>';
  list.querySelectorAll('[data-id]').forEach(row => {
    const item = items.find(entry => entry.id === row.dataset.id);
    row.querySelector('[data-edit]').addEventListener('click', () => openKnowledgeForm(item));
    row.querySelector('[data-delete]').addEventListener('click', async () => {
      if (!confirm(`¿Eliminar la definición “${item.term}”?`)) return;
      try { await request(`/api/sql-assistant/knowledge/${item.id}`, { method: 'DELETE' }); await loadKnowledge(); }
      catch (error) { alert(error.message); }
    });
  });
}

function openKnowledgeForm(item = null) {
  $('knowledgeForm').hidden = false;
  $('knowledgeForm').dataset.id = item?.id || '';
  $('knowledgeTerm').value = item?.term || '';
  $('knowledgeDefinition').value = item?.definition || '';
  $('knowledgeTerm').focus();
}

$('messageForm').addEventListener('submit', async event => {
  event.preventDefault();
  const input = $('userMessage');
  const button = $('sendMessage');
  const message = input.value.trim();
  if (!message || !state.catalogLoaded || button.disabled) return;
  button.disabled = true;
  input.readOnly = true;
  showNotice('Analizando la consulta…');
  try {
    const data = await request('/api/sql-assistant/conversation/messages', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message }),
    });
    input.value = '';
    state.messages = data.thread.messages || [];
    renderMessages();
    showNotice('');
    requestAnimationFrame(() => requestAnimationFrame(() => {
      $('messages').lastElementChild?.scrollIntoView({ block: 'nearest' });
    }));
  } catch (error) { showNotice(error.message); }
  finally { button.disabled = false; input.readOnly = false; input.focus({ preventScroll: true }); }
});

document.querySelectorAll('.sql-tab').forEach(button => button.addEventListener('click', async () => {
  document.querySelectorAll('.sql-tab').forEach(tab => { tab.classList.toggle('active', tab === button); tab.setAttribute('aria-selected', String(tab === button)); });
  const showChat = button.dataset.tab === 'chat';
  $('chatView').hidden = !showChat;
  $('knowledgeView').hidden = showChat;
  if (!showChat) await loadKnowledge().catch(error => { $('knowledgeList').textContent = error.message; });
}));

$('addKnowledge').addEventListener('click', () => openKnowledgeForm());
$('cancelKnowledge').addEventListener('click', () => { $('knowledgeForm').hidden = true; });
$('knowledgeForm').addEventListener('submit', async event => {
  event.preventDefault();
  const id = $('knowledgeForm').dataset.id;
  const payload = { term: $('knowledgeTerm').value.trim(), definition: $('knowledgeDefinition').value.trim() };
  try {
    await request(id ? `/api/sql-assistant/knowledge/${id}` : '/api/sql-assistant/knowledge', {
      method: id ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    $('knowledgeForm').reset();
    $('knowledgeForm').hidden = true;
    await loadKnowledge();
  } catch (error) { alert(error.message); }
});

async function init() {
  const prefill = sessionStorage.getItem('qaSqlPrefillV1');
  if (prefill) {
    sessionStorage.removeItem('qaSqlPrefillV1');
    $('userMessage').value = prefill.slice(0, 8000);
    $('userMessage').focus();
  }
  try {
    await loadCatalogStatus();
    await loadConversation();
  } catch (error) { showNotice(error.message); }
  $('sendMessage').disabled = !state.catalogLoaded;
}
init();
