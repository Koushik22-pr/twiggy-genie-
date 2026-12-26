// Everything from the server is written with textContent, so restaurant data can never run as HTML.
const $ = (s, el = document) => el.querySelector(s);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
let signup = false, busy = false, cities = [], centres = {}, lang = 'en-IN';
let places = [], cuisine = 'All', openMenu = null, cartState = { items: [] }, me = null;
const watching = new Set();

async function api(path, options = {}) {
  const res = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...options });
  const data = await res.json().catch(() => ({}));
  if (res.status >= 500) throw new Error('Something went wrong on our side. Please try again.');
  if (!res.ok) throw Object.assign(new Error(data.message || (typeof data.detail === 'string' ? data.detail : 'Please check the form.')), { code: data.error });
  return data;
}

const km = (a, b, c, d) => Math.hypot(a - c, (b - d) * Math.cos(a * Math.PI / 180)) * 111;

function profileForm(container) {
  container.replaceChildren($('#profileTemplate').content.cloneNode(true));
  const field = n => $(`[name=${n}]`, container), note = $('.locate-note', container);
  for (const c of cities) field('city').append(el('option', '', c));
  field('city').onchange = () => {
    // A new city must not keep the old city's coordinates or address.
    field('lat').value = field('lng').value = '';
    const was = field('city').dataset.was, now = field('city').value;
    if (was && was !== now) field('address').value = '';  // a street address belongs to one city
    field('city').dataset.was = now;
    note.textContent = '';
  };
  $('.locate', container).onclick = () => {
    note.textContent = 'Finding you…';
    navigator.geolocation.getCurrentPosition(pos => {
      const { latitude: lat, longitude: lng } = pos.coords;
      const [city, distance] = cities.map(c => [c, km(lat, lng, ...centres[c])]).sort((x, y) => x[1] - y[1])[0];
      if (distance > 40) { note.textContent = `We don't deliver where you are yet. Choose one of our cities and type a delivery address there.`; return; }
      field('city').value = city; field('city').onchange();
      field('lat').value = lat; field('lng').value = lng;
      note.textContent = `Location found in ${city}. Now add your street address.`;
    }, () => { note.textContent = 'Location is blocked. Choose your city and type the address.'; });
  };
}

function readForm(form) {
  const f = new FormData(form);
  const body = Object.fromEntries(f);
  body.allergens = f.getAll('allergens');
  for (const k of ['budget', 'lat', 'lng']) body[k] = body[k] ? Number(body[k]) : null;
  return body;
}

function showAuth() {
  $('#authView').hidden = false;
  for (const id of ['#appView', '#nav', '#tabs', '#location']) $(id).hidden = true;
  $('#authTitle').textContent = signup ? 'Create account' : 'Log in';
  $('#authSwitch').textContent = signup ? 'Have an account? Log in' : 'New here? Create an account';
  document.querySelectorAll('.signup-only').forEach(n => {
    n.hidden = !signup;
    n.querySelectorAll('input, select').forEach(i => i.disabled = !signup);
  });
}

async function showApp() {
  $('#authView').hidden = true;
  for (const id of ['#appView', '#nav', '#tabs', '#location']) $(id).hidden = false;
  me = await api('/api/me');
  $('#locationText').textContent = me.address.includes(me.city) ? me.address : `${me.address}, ${me.city}`;
  openMenu = null; cuisine = 'All';
  await Promise.all([loadPlaces(), refresh()]);
  show('home');
  const s = await api('/api/suggestions');
  $('#headline').textContent = s.headline;
  $('#chips').replaceChildren(...s.chips.map(text => {
    const b = el('button', '', text); b.onclick = () => send(text); return b;
  }));
}

function show(tab) {
  $('#homeView').hidden = tab !== 'home' || !!openMenu;
  $('#menuView').hidden = tab !== 'home' || !openMenu;
  $('#genieView').hidden = tab !== 'genie';
  document.body.dataset.tab = tab;
  document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('on', b.dataset.tab === tab));
}

function toast(text) {
  const t = $('#toast'); t.textContent = text; t.hidden = false;
  clearTimeout(t.timer); t.timer = setTimeout(() => t.hidden = true, 4000);
}

function ask(title, body, yes = 'Yes') {
  const d = $('#ask');
  $('#askTitle').textContent = title; $('#askBody').replaceChildren(body); $('#askYes').textContent = yes;
  d.returnValue = ''; d.showModal();
  return new Promise(done => d.addEventListener('close', () => done(d.returnValue === 'yes'), { once: true }));
}

// ---- restaurants

const art = c => `/static/art/${c.toLowerCase().replaceAll(' ', '-')}.svg`;
const rupees = band => '₹'.repeat(band);
function picture(c) { const i = el('img'); i.src = art(c); i.alt = ''; i.loading = 'lazy'; return i; }

async function loadPlaces() {
  places = await api('/api/browse');
  const kinds = ['All', ...new Set(places.map(p => p.cuisine).sort())];
  $('#cuisines').replaceChildren(...kinds.map(k => {
    const b = el('button', k === cuisine ? 'on' : '', k);
    b.onclick = () => { cuisine = k; [...$('#cuisines').children].forEach(x => x.classList.toggle('on', x === b)); drawPlaces(); };
    return b;
  }));
  drawPlaces();
}

function drawPlaces() {
  const q = $('#search').value.trim().toLowerCase(), sort = $('#sort').value;
  const list = places.filter(p => (cuisine === 'All' || p.cuisine === cuisine) &&
    (!q || p.name.toLowerCase().includes(q) || p.dish_names.some(d => d.includes(q))));
  list.sort((a, b) => (b.open_now - a.open_now) || (sort === 'eta' ? a.eta_minutes - b.eta_minutes : sort === 'price' ? a.price_band - b.price_band : b.rating - a.rating));
  $('#grid').replaceChildren(...list.map(p => {
    const card = el('button', 'place' + (p.open_now ? '' : ' closed'));
    const top = el('div', 'shot'); top.append(picture(p.cuisine), el('span', 'badge', p.open_now ? `${p.eta_minutes} min` : 'Closed now'));
    const title = el('div', 'row'); title.append(el('b', '', p.name), el('span', 'rating', `★ ${p.rating}`));
    const info = el('div', 'muted', `${p.cuisine} · ${rupees(p.price_band)} · ${p.distance_km} km`);
    const safe = el('div', 'muted', p.safe_dishes ? `${p.safe_dishes} dishes for you` : 'Nothing matches your diet');
    const body = el('div', 'body'); body.append(title, info, safe);
    card.append(top, body); card.onclick = () => openRestaurant(p.restaurant_id);
    return card;
  }));
  if (!list.length) $('#grid').append(el('p', 'muted', 'No restaurant matches. Try another search.'));
}

async function openRestaurant(id) {
  const data = await api(`/api/restaurants/${id}/menu`), r = data.restaurant;
  openMenu = data; show('home'); scrollTo(0, 0);
  const banner = el('div', 'banner'); banner.append(picture(r.cuisine));
  const genie = el('button', '', 'Let Genie pick for me');
  genie.disabled = !r.open_now;
  genie.onclick = () => { show('genie'); send(`order from ${r.name}, whatever they recommend`); };
  $('#menuHead').replaceChildren(banner, el('h2', '', r.name),
    el('p', 'muted', `★ ${r.rating} · ${r.cuisine} · ${r.distance_km} km · ${r.open_now ? `about ${r.eta_minutes} min` : 'Closed now'}`), genie,
    el('p', 'muted', data.hidden_for_safety ? `${data.hidden_for_safety} dishes hidden because of your diet or allergies.` : ''));
  drawDishes();
}

function drawDishes() {
  if (!openMenu) return;
  const open = openMenu.restaurant.open_now;
  $('#dishes').replaceChildren(...[...openMenu.dishes].sort((a, b) => b.rating - a.rating).map(d => {
    const info = el('div');
    const name = el('div'); name.append(el('span', `mark ${d.veg_type}`), el('b', '', d.name));
    name.firstChild.title = d.veg_type;
    info.append(name, el('div', '', `₹${d.price}`),
      el('div', 'muted', [`★ ${d.rating}`, d.spice_level >= 4 ? 'Spicy' : '', `${d.eta_minutes} min`, d.allergens.length ? `Contains ${d.allergens.join(', ').replaceAll('_', ' ')}` : ''].filter(Boolean).join(' · ')));
    const qty = cartState.items.find(i => i.dish_id === d.dish_id)?.quantity || 0;
    const row = el('div', 'dish'); row.append(info, open ? stepper(d.dish_id, qty) : el('span', 'muted', 'Closed'));
    return row;
  }));
  if (!openMenu.dishes.length) $('#dishes').append(el('p', 'muted', 'Nothing here matches your diet and allergies.'));
}

// ---- cart and checkout (same server rules as Genie)

function stepper(id, qty) {
  const change = async (quantity, replace_cart = false) => {
    try {
      drawCart(await api('/api/cart', { method: 'POST', body: JSON.stringify({ dish_id: id, quantity, mode: 'set', replace_cart }) }));
    } catch (err) {
      if (err.code === 'DIFFERENT_RESTAURANT') {
        if (await ask('Start a new cart?', el('p', '', 'Your cart has dishes from another restaurant. One order comes from one restaurant.'), 'Start new cart')) change(quantity, true);
      } else toast(err.message);
    }
  };
  if (!qty) { const add = el('button', 'add', 'Add'); add.onclick = () => change(1); return add; }
  const box = el('div', 'stepper'), less = el('button', '', '−'), more = el('button', '', '+');
  less.ariaLabel = 'One less'; more.ariaLabel = 'One more';
  less.onclick = () => change(qty - 1); more.onclick = () => change(qty + 1);
  box.append(less, el('b', '', qty), more);
  return box;
}

function drawCart(c) {
  cartState = c;
  const box = $('#cart'), count = c.items.reduce((n, i) => n + i.quantity, 0);
  $('#cartCount').textContent = count || '';
  drawDishes();
  if (!count) { box.replaceChildren(el('p', 'muted', 'Your cart is empty. Pick a restaurant or ask Genie.')); return; }
  const checkout = el('button', 'primary wide', 'Review order'); checkout.onclick = review;
  box.replaceChildren(el('div', 'muted', c.restaurant_name),
    ...c.items.map(i => { const r = el('div', 'line'); r.append(el('span', '', i.name), stepper(i.dish_id, i.quantity), el('b', '', `₹${i.line_total}`)); return r; }),
    el('div', 'total', `Total ₹${c.total}`), el('div', 'muted', `About ${c.eta_minutes} min`),
    el('div', 'warn', c.over_budget ? `Over your ₹${c.constraints.max_total} budget` : ''), checkout);
}

async function review(event, acknowledge = false) {
  try {
    const p = await api('/api/orders/preview', { method: 'POST', body: JSON.stringify({ acknowledge_over_budget: acknowledge }) });
    const body = el('div');
    body.append(el('p', 'muted', p.restaurant_name), ...p.items.map(i => el('div', '', `${i.quantity}× ${i.name} — ₹${i.line_total}`)),
      el('p', 'total', `Total ₹${p.total}`), el('p', '', `To ${p.address} · about ${p.eta_minutes} min`));
    if (await ask('Place this order?', body, 'Place order')) await place(p.confirmation_id, p.total);
  } catch (err) {
    if (err.code === 'OVER_BUDGET' && !acknowledge) {
      if (await ask('Over your budget', el('p', '', `This cart is ₹${cartState.total}, above your ₹${cartState.constraints.max_total} budget.`), 'Continue anyway')) review(null, true);
    } else toast(err.message);
  }
}

async function place(confirmation_id, total) {
  try {
    const order = await api('/api/orders', { method: 'POST', body: JSON.stringify({ confirmation_id }) });
    toast(`Order ${order.order_id} placed`);
    watch(order.order_id); refresh();
  } catch (err) {
    const next = err.message.match(/confirmation_id=(\S+)/);
    if (err.code === 'SECOND_CONFIRMATION_REQUIRED' && next) {
      if (await ask('Please confirm again', el('p', '', `This is a large order of ₹${total}. Place it?`), 'Yes, place it')) await place(next[1], total);
    } else toast(err.message);
  }
}

function add(node) { $('#messages').append(node); $('#messages').scrollTop = $('#messages').scrollHeight; return node; }

function drawOrders(list) {
  const box = $('#orders');
  if (!list.length) { box.className = 'muted'; box.textContent = 'No orders yet'; return; }
  box.className = '';
  box.replaceChildren(...list.slice(0, 4).map(o => {
    const d = el('div', 'order'); d.append(el('b', '', o.restaurant_name), el('div', 'muted', `₹${o.total} · ${o.status.replaceAll('_', ' ').toLowerCase()}`));
    const done = ['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY', 'DELIVERED'].indexOf(o.status);
    if (o.status !== 'CANCELLED') {
      const bar = el('div', 'progress');
      for (let i = 0; i < 5; i++) bar.append(el('i', i <= done ? 'on' : ''));
      d.append(bar);
    }
    if (!['DELIVERED', 'CANCELLED'].includes(o.status)) watch(o.order_id);
    return d;
  }));
}

async function refresh() {
  drawCart(await api('/api/cart'));
  drawOrders(await api('/api/orders'));
}

// Live tracking: the server pushes each status change into the chat (SSE).
function watch(id) {
  if (watching.has(id)) return;
  watching.add(id);
  const source = new EventSource(`/api/orders/${id}/stream`);
  let first = true;
  source.onmessage = async e => {
    const { status } = JSON.parse(e.data);
    if (!first) { add(el('div', 'status', `${id}: ${status.replaceAll('_', ' ').toLowerCase()}`)); drawOrders(await api('/api/orders')); }
    first = false;
    if (['DELIVERED', 'CANCELLED'].includes(status)) source.close();
  };
}

function speak(text) {
  if (!$('#speak').checked || !window.speechSynthesis) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text.replaceAll('₹', 'rupees ').replaceAll('•', ''));
  u.lang = lang; speechSynthesis.speak(u);
}

async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true; $('#send').disabled = true; $('#input').value = '';
  document.querySelectorAll('.actions').forEach(n => n.remove());
  add(el('div', 'msg me', text));
  let bubble = null, trace = null, reply = '';
  try {
    const res = await fetch('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: text }) });
    if (res.status === 401) return showAuth();
    if (!res.ok) throw new Error((await res.json()).detail);
    const reader = res.body.getReader(), decoder = new TextDecoder();
    let buffer = '', askYes = false;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n'); buffer = parts.pop();
      for (const part of parts) {
        const e = JSON.parse(part.slice(6));
        if (e.type === 'tool_call') {
          if (!trace) { trace = add(el('details', 'trace')); trace.open = true; trace.append(el('summary', '', 'Tool calls')); }
          trace.append(el('div', '', `→ ${e.name}(${JSON.stringify(e.args)})`)); bubble = null;
        } else if (e.type === 'tool_result') {
          trace.append(el('div', e.ok ? '' : 'fail', `${e.ok ? '✓' : '✕'} ${e.summary}`));
        } else if (e.type === 'token') {
          if (!bubble) bubble = add(el('div', 'msg bot'));
          bubble.textContent += e.text; reply += e.text; $('#messages').scrollTop = $('#messages').scrollHeight;
        } else if (e.type === 'cart') drawCart(e.cart);
        else if (e.type === 'preview') askYes = true;
        else if (e.type === 'order') { askYes = false; watch(e.order.order_id); drawOrders(await api('/api/orders')); }
      }
    }
    if (askYes || /\(yes \/ no\)|\(haan \/ nahi\)/.test(reply)) {
      const row = add(el('div', 'actions'));
      for (const [label, msg] of [['Yes', 'yes'], ['No', 'no']]) { const b = el('button', label === 'No' ? 'ghost' : '', label); b.onclick = () => send(msg); row.append(b); }
    }
    speak(reply);
    refresh();
  } catch (err) {
    add(el('div', 'msg bot', err.message || 'Connection lost. Check your orders before retrying.'));
  } finally {
    busy = false; $('#send').disabled = false; $('#input').focus();
  }
}

// Voice input (Chrome and Edge). Speaking turns spoken replies on.
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!Recognition) $('#mic').hidden = true;
else $('#mic').onclick = () => {
  const r = new Recognition(); r.lang = lang;
  $('#mic').classList.add('live');
  r.onresult = e => { show('genie'); $('#speak').checked = true; send(e.results[0][0].transcript); };
  r.onend = r.onerror = () => $('#mic').classList.remove('live');
  r.start();
};

$('#chatForm').onsubmit = e => { e.preventDefault(); send($('#input').value); };
$('#authSwitch').onclick = () => { signup = !signup; showAuth(); };
$('#authForm').onsubmit = async e => {
  e.preventDefault(); $('#authError').textContent = '';
  const body = readForm(e.target);
  try {
    await api(signup ? '/api/signup' : '/api/login', { method: 'POST', body: JSON.stringify(signup ? { ...body, name: body.name || 'Guest' } : { email: body.email, password: body.password }) });
    await showApp();
  } catch (err) { $('#authError').textContent = err.message; }
};
$('#location').onclick = () => $('#profileBtn').click();
$('#search').oninput = drawPlaces;
$('#sort').onchange = drawPlaces;
$('#back').onclick = () => { openMenu = null; show('home'); };
document.querySelectorAll('#tabs button').forEach(b => b.onclick = () => { if (b.dataset.tab === 'home') openMenu = null; show(b.dataset.tab); });
$('#heroForm').onsubmit = e => { e.preventDefault(); const t = $('#heroInput').value; if (!t.trim()) return; $('#heroInput').value = ''; show('genie'); send(t); };
document.addEventListener('click', e => { if (!e.target.closest('#nav summary')) $('#nav').open = false; });
$('#profileBtn').onclick = async () => {
  const form = $('#profileForm'), me = await api('/api/me');
  profileForm($('.profile-fields', form));
  for (const k of ['city', 'address', 'diet', 'budget', 'lat', 'lng']) $(`[name=${k}]`, form).value = me[k] ?? '';
  $('[name=city]', form).dataset.was = me.city;
  form.querySelectorAll('[name=allergens]').forEach(c => c.checked = me.allergens.includes(c.value));
  $('#profileError').textContent = '';
  $('#profileDialog').showModal();
};
$('#profileForm').onsubmit = async e => {
  if (e.submitter.value !== 'save') return;
  e.preventDefault();
  try { await api('/api/me', { method: 'PUT', body: JSON.stringify(readForm(e.target)) }); $('#profileDialog').close(); showApp(); }
  catch (err) { $('#profileError').textContent = err.message; }
};
$('#mcpBtn').onclick = async () => {
  const { token } = await api('/api/mcp-token', { method: 'POST' });
  $('#mcpText').textContent = `URL:    ${location.origin}/mcp\nHeader: Authorization: Bearer ${token}\n\nCursor (~/.cursor/mcp.json):\n` +
    JSON.stringify({ mcpServers: { twiggy: { url: `${location.origin}/mcp`, headers: { Authorization: `Bearer ${token}` } } } }, null, 2);
  $('#mcpDialog').showModal();
};
$('#resetBtn').onclick = async () => { await api('/api/chat/reset', { method: 'POST' }); $('#messages').replaceChildren(); refresh(); };
$('#logoutBtn').onclick = async () => { await api('/api/logout', { method: 'POST' }); location.reload(); };

(async () => {
  ({ cities, centres } = await api('/api/meta'));
  profileForm($('#authForm .profile-fields'));
  try { await api('/api/me'); await showApp(); } catch { showAuth(); }
})();
