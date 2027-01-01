/* Rummage client: one file, no build step.
 *
 * Two things it must get right: streaming progress during a slow research
 * turn, and never making it ambiguous whether a recipe is saved yet.
 */

const state = {
  token: localStorage.getItem('rummage_token') || '',
  conversationId: null,
  view: 'chat',
  authMode: 'login',
  profile: { appliances: '', diet: '', dislikes: '' },
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

async function api(path, options = {}) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  const response = await fetch(path, { ...options, headers });
  if (response.status === 401) {
    signOut();
    throw new Error('signed out');
  }
  if (!response.ok) {
    const text = await response.text();
    throw new Error(`${response.status}: ${text.slice(0, 200)}`);
  }
  if (response.status === 204) return null;
  return response.json();
}

/* ---------------------------------------------------------------- auth --- */

async function showAuth(message) {
  $('#auth').hidden = false;
  $('#chat').hidden = true;
  $('#library').hidden = true;
  $('#history').hidden = true;
  $('#kitchen').hidden = true;
  $('#logout').hidden = true;
  $('#nav').hidden = true;
  const error = $('#auth-error');
  error.hidden = !message;
  error.textContent = message || '';

  // A fresh install has no household, so offer to create one instead of a
  // sign-in form that could not possibly succeed.
  try {
    const { initialized } = await fetch('/auth/initialized').then((r) => r.json());
    setAuthMode(initialized ? 'login' : 'first');
  } catch {
    setAuthMode('login');
  }
}

function setAuthMode(mode) {
  state.authMode = mode;
  $('#household-field').hidden = mode !== 'first';
  $('#invite-field').hidden = mode !== 'join';
  $('#auth-submit').textContent = {
    login: 'Sign in',
    first: 'Create household',
    join: 'Join household',
  }[mode];
  $('#auth-title').textContent = mode === 'first' ? 'Set up your kitchen' : "Who's cooking?";
  $('#mode-first').hidden = mode !== 'login';
  $('#mode-join').hidden = mode === 'join';
  $('#mode-login').hidden = mode === 'login';
}

async function submitAuth(event) {
  event.preventDefault();
  const form = new FormData(event.target);
  const body = {
    username: form.get('username'),
    password: form.get('password'),
  };
  if (state.authMode === 'first') body.household_name = form.get('household_name') || 'Home';
  if (state.authMode === 'join') body.invite_code = form.get('invite_code');
  const path = { login: '/auth/login', first: '/auth/first-user', join: '/auth/join' }[state.authMode];
  try {
    // Raw fetch, not api(): a rejected password is a 401, and api() would
    // treat that as "your session expired" and wipe the form.
    const response = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.detail || `sign in failed (${response.status})`);
    state.token = payload.token;
    localStorage.setItem('rummage_token', payload.token);
    await boot();
  } catch (error) {
    $('#auth-error').hidden = false;
    $('#auth-error').textContent = error.message;
  }
}

function signOut() {
  state.token = '';
  state.conversationId = null;
  localStorage.removeItem('rummage_token');
  showAuth();
}

/* ---------------------------------------------------------------- views -- */

function showView(view) {
  state.view = view;
  $('#auth').hidden = true;
  $('#chat').hidden = view !== 'chat';
  $('#library').hidden = view !== 'library';
  $('#history').hidden = view !== 'history';
  $('#kitchen').hidden = view !== 'kitchen';
  $$('.tab').forEach((tab) => tab.classList.toggle('active', tab.dataset.view === view));
  if (view === 'library') loadLibrary();
  if (view === 'history') loadHistory();
  if (view === 'kitchen') loadProfile();
}

async function loadProfile() {
  try {
    state.profile = await api('/profile');
  } catch { /* keep the empty defaults */ }
  const form = $('#profile-form');
  form.appliances.value = state.profile.appliances || '';
  form.diet.value = state.profile.diet || '';
  form.dislikes.value = state.profile.dislikes || '';
}

/* ------------------------------------------------------------ rendering -- */

function bubble(role, text) {
  const node = document.createElement('div');
  node.className = `msg ${role}`;
  node.textContent = text;
  $('#thread').append(node);
  scrollThread();
  return node;
}

function scrollThread() {
  const thread = $('#thread');
  window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
}

function ingredientRows(ingredients) {
  if (!ingredients.length) return '<p class="hint">No ingredients listed.</p>';
  return `<table class="ingredients">${ingredients.map((item) => `
    <tr>
      <td class="qty">${esc([item.quantity, item.unit].filter(Boolean).join(' ') || '—')}</td>
      <td>${esc(item.name)}${item.prep ? `, ${esc(item.prep)}` : ''}${item.guessed ? '<span class="guessed">guessed</span>' : ''}</td>
    </tr>`).join('')}</table>`;
}

function recipeCard(recipe, sources = []) {
  const node = document.createElement('article');
  node.className = 'card';
  const missing = (recipe.ingredients || []).filter((i) => !i.quantity).length;
  node.innerHTML = `
    <header>
      <h3>${esc(recipe.title)}</h3>
      <span class="badge ${esc(recipe.mode || 'found')}">${esc(recipe.mode || 'found')}</span>
    </header>
    <div class="meta">
      ${recipe.time_note ? `<span>${esc(recipe.time_note)}</span>` : ''}
      ${recipe.servings ? `<span>serves ${esc(recipe.servings)}</span>` : ''}
      ${(recipe.equipment || []).length ? `<span>${esc(recipe.equipment.join(', '))}</span>` : ''}
      ${missing ? `<span class="badge thin">${missing} without amounts</span>` : ''}
    </div>
    ${ingredientRows(recipe.ingredients || [])}
    <ol class="steps">${(recipe.steps || []).map((s) => `<li>${esc(s.text)}</li>`).join('')}</ol>
    ${(recipe.gaps || []).length ? `<ul class="gaps">${recipe.gaps.map((g) => `<li>${esc(g.note)}</li>`).join('')}</ul>` : ''}
    <div class="row">
      <button class="primary save">Save to library</button>
      ${recipe.source_url ? `<a href="${esc(recipe.source_url)}" target="_blank" rel="noreferrer">source</a>` : ''}
    </div>
    ${sources.length ? `<div class="sources">${sources.map((s) => `<a href="${esc(s.url)}" target="_blank" rel="noreferrer">${esc(s.title || s.url)}</a>`).join('')}</div>` : ''}
  `;
  const save = node.querySelector('.save');
  save.addEventListener('click', async () => {
    save.disabled = true;
    try {
      await api('/recipes', {
        method: 'POST',
        body: JSON.stringify({ ...recipe, source_conversation_id: state.conversationId }),
      });
      save.textContent = 'Saved';
      save.classList.remove('primary');
    } catch (error) {
      save.disabled = false;
      save.textContent = `Save failed: ${error.message}`;
    }
  });
  return node;
}

/* ------------------------------------------------------------------ chat -- */

function progressList() {
  const node = document.createElement('div');
  node.className = 'progress';
  $('#thread').append(node);
  return node;
}

function step(list, text, done = true) {
  const previous = list.querySelector('.step:not(.done)');
  if (previous && done) previous.classList.add('done');
  const node = document.createElement('div');
  node.className = 'step';
  node.textContent = text;
  list.append(node);
  scrollThread();
}

function handleEvent(event, list) {
  switch (event.type) {
    case 'conversation':
      state.conversationId = event.id;
      break;
    case 'plan':
      step(list, event.intent === 'research'
        ? 'Going looking for recipes'
        : 'Answering from what I know');
      // Say what it thinks you asked for. A constraint silently dropped is
      // how you end up with a deep-fried answer to a request for baked.
      if ((event.constraints || []).length) {
        step(list, `Working to: ${event.constraints.join(' · ')}`);
      }
      break;
    case 'library':
      step(list, `Checked your library — ${event.count} saved recipe(s)`);
      break;
    case 'queries':
      step(list, `${event.refined ? 'Refined queries' : 'Searched'}: ${event.queries.join(' · ')}`);
      break;
    case 'search':
      step(list, event.engine
        ? `Found ${event.count} pages via ${event.engine}`
        : 'No web results — is a SearXNG instance configured?');
      break;
    case 'extract':
      step(list, `${event.ok ? 'Read' : 'Skipped'} ${event.title || event.url}${event.ok ? '' : ` (${event.note})`}`);
      break;
    case 'reflect':
      step(list, 'Not enough usable recipes — refining');
      break;
    case 'found':
      step(list, `${event.count} complete recipe(s) found`);
      break;
    case 'text':
      bubble('assistant', event.text);
      break;
    case 'card': {
      const card = recipeCard(event.recipe, event.sources);
      $('#thread').append(card);
      scrollThread();
      break;
    }
    case 'remember':
      showRememberChips(event.items);
      break;
    case 'warning': {
      const node = document.createElement('div');
      node.className = 'callout';
      node.textContent = `⚠ ${event.message}`;
      $('#thread').append(node);
      scrollThread();
      break;
    }
    case 'error':
      bubble('assistant', `⚠ ${event.message}`);
      break;
    default:
      break;
  }
}

function showRememberChips(items) {
  for (const item of items) {
    const chip = document.createElement('div');
    chip.className = 'chip';
    chip.innerHTML = `<span>Noted: ${esc(item.text)}</span>`;
    const undo = document.createElement('button');
    undo.className = 'ghost';
    undo.textContent = '✕';
    undo.title = 'Undo';
    undo.addEventListener('click', () => undoRemember(item, chip));
    chip.append(undo);
    $('#thread').append(chip);
  }
  scrollThread();
}

async function undoRemember(item, chip) {
  const field = { appliance: 'appliances', diet: 'diet', dislike: 'dislikes' }[item.kind] || 'appliances';
  const parts = (state.profile[field] || '')
    .split(',')
    .map((p) => p.trim())
    .filter((p) => p && p.toLowerCase() !== item.text.toLowerCase());
  state.profile[field] = parts.join(', ');
  try {
    state.profile = await api('/profile', {
      method: 'PUT',
      body: JSON.stringify(state.profile),
    });
    chip.remove();
  } catch { /* leave the chip so the user can retry */ }
}

async function send(event) {
  event.preventDefault();
  const input = $('#message');
  const message = input.value.trim();
  if (!message) return;
  input.value = '';
  bubble('user', message);
  if (!$('#thread-title').textContent) {
    $('#thread-title').textContent = message.length > 60 ? `${message.slice(0, 60)}…` : message;
  }
  const list = progressList();
  $('#send').disabled = true;

  try {
    const response = await fetch('/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${state.token}` },
      body: JSON.stringify({ message, conversation_id: state.conversationId }),
    });
    if (response.status === 401) { signOut(); return; }
    if (!response.ok || !response.body) throw new Error(`chat failed: ${response.status}`);

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let split;
      while ((split = buffer.indexOf('\n\n')) !== -1) {
        const chunk = buffer.slice(0, split);
        buffer = buffer.slice(split + 2);
        const line = chunk.split('\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        try {
          handleEvent(JSON.parse(line.slice(6)), list);
        } catch { /* ignore malformed frames */ }
      }
    }
  } catch (error) {
    bubble('assistant', `⚠ ${error.message}`);
  } finally {
    $('#send').disabled = false;
    input.focus();
  }
}

/* --------------------------------------------------------------- library -- */

async function loadLibrary(query = '') {
  const path = query ? `/recipes?q=${encodeURIComponent(query)}` : '/recipes';
  let recipes = [];
  try {
    recipes = await api(path);
  } catch (error) {
    $('#recipe-list').innerHTML = `<p class="error">${esc(error.message)}</p>`;
    return;
  }
  const list = $('#recipe-list');
  if (!recipes.length) {
    list.innerHTML = `<p class="hint">${query ? 'Nothing matched.' : 'Nothing saved yet. Ask for something in Chat, then save the card.'}</p>`;
    return;
  }
  list.innerHTML = '';
  for (const recipe of recipes) {
    const row = document.createElement('div');
    row.className = 'recipe-row';
    row.innerHTML = `
      <div>
        <div>${esc(recipe.title)}</div>
        <div class="sub">${esc(recipe.mode)}${recipe.time_note ? ` · ${esc(recipe.time_note)}` : ''}${recipe.cooked_at ? ` · cooked ${esc(recipe.cooked_at.slice(0, 10))}` : ''}</div>
      </div>
      <div class="stars">${recipe.rating ? '★'.repeat(recipe.rating) : ''}</div>`;
    row.addEventListener('click', () => openRecipe(recipe.id));
    list.append(row);
  }
}

async function openRecipe(id) {
  const recipe = await api(`/recipes/${id}`);
  const card = recipeCard(recipe, recipe.source_url
    ? [{ title: recipe.source_title || recipe.source_url, url: recipe.source_url }]
    : []);
  card.querySelector('.save').replaceWith(editControls(recipe, card));
  $('#recipe-list').replaceChildren(card);
}

function editControls(recipe, card) {
  const box = document.createElement('div');
  box.className = 'row';
  box.style.flexWrap = 'wrap';

  const rating = document.createElement('select');
  rating.innerHTML = `<option value="">unrated</option>${[1, 2, 3, 4, 5]
    .map((n) => `<option value="${n}" ${recipe.rating === n ? 'selected' : ''}>${'★'.repeat(n)}</option>`)
    .join('')}`;

  const cooked = document.createElement('button');
  cooked.className = 'ghost';
  cooked.textContent = recipe.cooked_at ? `Cooked ${recipe.cooked_at.slice(0, 10)}` : 'Mark cooked';

  const note = document.createElement('button');
  note.className = 'ghost';
  note.textContent = recipe.what_id_change ? 'Edit note' : 'What I would change';

  const back = document.createElement('button');
  back.className = 'ghost';
  back.textContent = 'Back';
  back.addEventListener('click', () => loadLibrary($('#search').value));

  const patch = async (body) => {
    const updated = await api(`/recipes/${recipe.id}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    });
    Object.assign(recipe, updated);
  };

  rating.addEventListener('change', async () => {
    await patch({ rating: rating.value ? Number(rating.value) : null });
    loadLibrary($('#search').value);
  });

  cooked.addEventListener('click', async () => {
    await patch({ cooked: !recipe.cooked_at });
    loadLibrary($('#search').value);
    openRecipe(recipe.id);
  });

  note.addEventListener('click', async () => {
    const value = window.prompt('What would you change next time?', recipe.what_id_change || '');
    if (value === null) return;
    await patch({ what_id_change: value });
    loadLibrary($('#search').value);
    openRecipe(recipe.id);
  });

  box.append(rating, cooked, note, back);
  return box;
}

/* --------------------------------------------------------------- history -- */

async function loadHistory() {
  const list = $('#history-list');
  let items = [];
  try {
    items = await api('/conversations');
  } catch (error) {
    list.innerHTML = `<p class="error">${esc(error.message)}</p>`;
    return;
  }
  if (!items.length) {
    list.innerHTML = '<p class="hint">No chats yet.</p>';
    return;
  }
  list.innerHTML = '';
  for (const item of items) {
    const row = document.createElement('div');
    row.className = 'recipe-row';
    row.innerHTML = `
      <div>
        <div>${esc(item.title || 'Untitled chat')}</div>
        <div class="sub">${esc((item.updated_at || '').slice(0, 16))} · ${item.messages} message(s)</div>
      </div>`;
    row.addEventListener('click', () => openConversation(item.id));
    list.append(row);
  }
}

async function openConversation(id) {
  let conversation;
  try {
    conversation = await api(`/conversations/${id}`);
  } catch (error) {
    window.alert(`Could not open that chat: ${error.message}`);
    return;
  }
  state.conversationId = conversation.id;
  $('#thread').replaceChildren();
  for (const message of conversation.messages) {
    if (message.role === 'user') {
      bubble('user', message.content);
      continue;
    }
    if (message.content) bubble('assistant', message.content);
    // The card is stored with the turn, so a resumed thread shows the recipe
    // it produced instead of a reply that talks about a recipe you cannot see.
    if (message.meta && message.meta.card) {
      $('#thread').append(recipeCard(message.meta.card, message.meta.sources || []));
    }
  }
  $('#thread-title').textContent = conversation.title || '';
  showView('chat');
  scrollThread();
}

function newChat() {
  state.conversationId = null;
  $('#thread').replaceChildren();
  $('#thread-title').textContent = '';
  showView('chat');
  $('#message').focus();
}

/* ------------------------------------------------------------------ boot -- */

async function checkCapabilities() {
  try {
    const config = await fetch('/config').then((r) => r.json());
    const banner = $('#banner');
    if (config.search === 'none') {
      banner.hidden = false;
      banner.textContent =
        'No search engine configured. Rummage can chat and search your saved ' +
        'library, but it cannot look anything up, so any recipe it gives you ' +
        'is invented. Set RUMMAGE_SEARXNG_URL and restart to fix this.';
    } else {
      banner.hidden = true;
      banner.textContent = '';
    }
  } catch { /* capability reporting is not worth failing boot over */ }
}

async function boot() {
  if (!state.token) { showAuth(); return; }
  try {
    await api('/profile');
  } catch {
    return; // api() already showed the auth panel
  }
  $('#logout').hidden = false;
  $('#nav').hidden = false;
  await checkCapabilities();
  showView('chat');
  $('#message').focus();
}

function wire() {
  $('#auth-form').addEventListener('submit', submitAuth);
  $('#mode-first').addEventListener('click', (event) => {
    event.preventDefault();
    setAuthMode('first');
  });
  $('#mode-join').addEventListener('click', (event) => {
    event.preventDefault();
    setAuthMode('join');
  });
  $('#mode-login').addEventListener('click', (event) => {
    event.preventDefault();
    setAuthMode('login');
  });
  $('#logout').addEventListener('click', signOut);
  $$('.tab').forEach((tab) => tab.addEventListener('click', () => showView(tab.dataset.view)));
  $('#chat-form').addEventListener('submit', send);
  $('#new-chat').addEventListener('click', newChat);
  $('#message').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) send(event);
  });
  $('#search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    loadLibrary($('#search').value.trim());
  });
  $('#profile-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = new FormData(event.target);
    state.profile = await api('/profile', {
      method: 'PUT',
      body: JSON.stringify({
        appliances: form.get('appliances'),
        diet: form.get('diet'),
        dislikes: form.get('dislikes'),
      }),
    });
    event.target.querySelector('button').textContent = 'Saved';
    setTimeout(() => { event.target.querySelector('button').textContent = 'Save'; }, 1500);
  });
}

wire();
setAuthMode('login');
boot();
