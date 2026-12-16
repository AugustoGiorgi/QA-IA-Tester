import { authFetch, authHeaders } from './auth.js?v=20261001-2';

const out = document.getElementById('out');
const fileInput = document.getElementById('file');
const chatBox = document.createElement('section');
chatBox.id = 'chatbox';
chatBox.style.display = 'none';
chatBox.innerHTML = `
  <h3>Chat sobre este documento</h3>
  <div id="chatLog" class="chat-log"></div>
  <div class="chat-row">
    <input id="chatQ" type="text" placeholder="Preguntá algo sobre el documento..." />
    <button id="chatSend" type="button">Enviar</button>
  </div>
`;
out.insertAdjacentElement('afterend', chatBox);

const input = chatBox.querySelector('#chatQ');
const button = chatBox.querySelector('#chatSend');
const log = chatBox.querySelector('#chatLog');
let version = 0;
let sessionId = null;
let ready = null;
let sending = false;

function reset() {
  version += 1;
  sessionId = null;
  ready = null;
  sending = false;
  log.replaceChildren();
  input.value = '';
  input.disabled = button.disabled = false;
  chatBox.style.display = 'none';
}

function addMessage(role, text) {
  const entry = document.createElement('div');
  entry.className = 'msg ' + role;
  entry.textContent = text;
  log.appendChild(entry);
  log.scrollTop = log.scrollHeight;
}

async function readResponse(response) {
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `No se pudo completar la consulta (HTTP ${response.status}).`);
  return data;
}

window.addEventListener('df:explanation-reset', reset);
fileInput.addEventListener('change', reset);
window.addEventListener('df:explanation-ready', event => {
  reset();
  if (!event.detail?.file || !event.detail.explanation) return;
  ready = event.detail;
  chatBox.style.display = 'block';
});

async function sendQuestion() {
  const question = input.value.trim();
  if (!question || !ready || sending) return;
  const current = version;
  sending = true;
  input.disabled = button.disabled = true;
  try {
    // Start only after a successful explanation and when the user asks a question.
    if (!sessionId) {
      const body = new FormData();
      body.append('file', ready.file);
      body.append('explanation', ready.explanation);
      const response = await authFetch('/api/chat/start', { method: 'POST', headers: authHeaders(), body });
      const data = await readResponse(response);
      if (current !== version) return;
      if (!data.session_id) throw new Error('No se pudo preparar el chat.');
      sessionId = data.session_id;
    }
    if (current !== version) return;
    addMessage('user', question);
    input.value = '';
    const response = await authFetch('/api/chat/ask', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ session_id: sessionId, question }),
    });
    const data = await readResponse(response);
    if (current === version) addMessage('assistant', data.answer || 'Sin respuesta');
  } catch (error) {
    if (current === version) addMessage('assistant', error.message || 'No se pudo completar la consulta.');
  } finally {
    if (current === version) {
      sending = false;
      input.disabled = button.disabled = false;
      input.focus();
    }
  }
}

button.addEventListener('click', sendQuestion);
input.addEventListener('keydown', event => {
  if (event.key === 'Enter') {
    event.preventDefault();
    sendQuestion();
  }
});
