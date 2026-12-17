// Only the outer page owns the declaration, even when a module runs in an iframe.
const embedded = window.frameElement?.classList.contains('module-frame');
const endpoint = '/api/qa-profile';
let activeName = '';
export const declaredName = () => activeName;

export function profileRequired() {
  if (embedded) window.parent.postMessage({ type: 'qa-profile-required' }, location.origin);
  else window.dispatchEvent(new Event('qa-profile-required'));
}

async function requestProfile(declaration) {
  const response = await fetch(endpoint, {
    credentials: 'same-origin', cache: 'no-store',
    ...(declaration && {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(declaration),
    }),
  });
  if (response.status === 422) throw new Error('Revisá el nombre y el apellido. Usá letras, espacios, guiones o apóstrofes.');
  if (!response.ok) throw new Error('No se pudo consultar el perfil. Volvé a intentar.');
  return (await response.json()).profile;
}

function setupProfile(ready) {
  const css = document.createElement('link');
  css.rel = 'stylesheet';
  css.href = '/app/profile.css?v=20261217-1';
  document.head.append(css);

  const badge = document.createElement('button');
  badge.type = 'button';
  badge.className = 'qa-identity';
  badge.hidden = true;
  badge.setAttribute('aria-haspopup', 'dialog');
  badge.innerHTML = '<span aria-hidden="true"></span><strong></strong><small>Cambiar persona</small>';
  const actions = document.querySelector('.topbar-actions');
  if (actions) actions.append(badge);
  else {
    const bar = document.createElement('div');
    bar.className = 'qa-identity-bar';
    bar.append(badge);
    document.body.prepend(bar);
  }

  const dialog = document.createElement('dialog');
  dialog.className = 'qa-declaration';
  dialog.setAttribute('aria-labelledby', 'qa-declaration-title');
  dialog.innerHTML = `
    <form>
      <strong>QA Doc Analyzer</strong>
      <h2 id="qa-declaration-title"></h2>
      <p>Tu actividad y el consumo de IA se registran a este nombre. Este navegador lo recordará durante 180 días.</p>
      <label>Nombre<input name="first_name" maxlength="59" autocomplete="given-name" required autofocus /></label>
      <label>Apellido<input name="last_name" maxlength="60" autocomplete="family-name" required /></label>
      <p role="alert"></p>
      <div>
        <button type="button" hidden>Cancelar</button>
        <button type="submit">Continuar</button>
      </div>
    </form>`;
  document.body.append(dialog);
  const form = dialog.querySelector('form');
  const cancel = form.querySelector('[type=button]');
  const submit = form.querySelector('[type=submit]');
  const error = form.querySelector('[role=alert]');
  const channel = 'BroadcastChannel' in window ? new BroadcastChannel('qa-profile') : null;

  function showForm(switching = false) {
    if (!switching) {
      badge.hidden = true;
      activeName = '';
    }
    cancel.hidden = !switching;
    form.reset();
    error.textContent = '';
    form.querySelector('h2').textContent = switching ? 'Cambiar persona' : '¿Quién usa la app?';
    if (!dialog.open) dialog.showModal();
  }

  function display(profile) {
    const previous = activeName;
    activeName = profile.first_name + ' ' + profile.last_name;
    badge.querySelector('span').textContent = (profile.first_name[0] + profile.last_name[0]).toUpperCase();
    badge.querySelector('strong').textContent = activeName;
    badge.title = activeName + ' · Cambiar persona';
    badge.hidden = false;
    dialog.close();
    const responsible = document.querySelector('#qualityQa[data-new-record]');
    if (responsible && responsible.value === previous) responsible.value = activeName;
    ready();
  }

  async function refresh() {
    try {
      const profile = await requestProfile();
      if (profile) display(profile);
      else showForm();
    } catch {
      showForm();
      error.textContent = 'No pudimos recuperar tu nombre.';
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.textContent = 'Reintentar';
      retry.onclick = refresh;
      error.append(retry);
    }
  }

  dialog.oncancel = event => {
    if (cancel.hidden || submit.disabled) event.preventDefault();
  };
  cancel.onclick = () => dialog.close();
  badge.onclick = () => showForm(true);
  form.onsubmit = async event => {
    event.preventDefault();
    if (submit.disabled) return;
    error.textContent = '';
    submit.disabled = cancel.disabled = true;
    try {
      const saved = await requestProfile(Object.fromEntries(new FormData(form)));
      // Verify that the browser actually accepted the HttpOnly cookie.
      const profile = await requestProfile();
      if (!profile || saved.first_name !== profile.first_name || saved.last_name !== profile.last_name) {
        showForm();
        error.textContent = 'No se pudo recordar tu nombre. Habilitá las cookies para este sitio y volvé a intentar.';
        return;
      }
      display(profile);
      channel?.postMessage('changed');
    } catch (err) {
      error.textContent = err instanceof TypeError ? 'Revisá tu conexión y volvé a intentar.' : err.message;
    } finally {
      submit.disabled = cancel.disabled = false;
    }
  };

  window.addEventListener('qa-profile-required', () => showForm());
  window.addEventListener('message', event => {
    if (event.origin === location.origin && event.source === document.querySelector('.module-frame')?.contentWindow
        && event.data?.type === 'qa-profile-required') showForm();
  });
  if (channel) channel.onmessage = refresh;
  window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
  refresh();
}

export const profileReady = embedded ? Promise.resolve() : new Promise(setupProfile);
