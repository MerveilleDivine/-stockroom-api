import { ApiError, createClient, readPending, writePending } from './requests.js';
const $ = id => document.getElementById(id);
const review = location.pathname === "/demo" || location.pathname === "/demo/";
const cart = new Map(), pending = new Map();
let token = null, user = null, busy = false, productsAfter = '', ordersAfter = '', movementSku = '', movementAfter = 0;

function element(tag, value) { const el = document.createElement(tag); if (value !== undefined) el.textContent = value; return el; }
function button(label, fn) { const el = element('button', label); el.type = 'button'; el.addEventListener('click', () => run(fn)); return el; }
function notice(message, error = false) { $('notice').textContent = message; $('notice').hidden = !message; $('notice').classList.toggle('error', error); }
const api = createClient(() => token, resetSession, review ? "/demo/api" : "");
if (review) {
  document.title = "Stockroom | Sample workspace";
  $("signin-title").textContent = "Explore Stockroom";
  $("login").hidden = true;
  $("review-entry").hidden = $("review-return").hidden = false;
  $("logout").textContent = "End demo";
}
function savePending() { if (!review) writePending(user.id, pending); }
function restorePending() {
  pending.clear();
  if (review) return;
  const saved = readPending(user.id);
  if (!saved.length) return;
  for (const [name, entry] of saved) {
    if (!['reserve','restock'].includes(name)) continue;
    pending.set(name, entry);
    const [path, body] = JSON.parse(entry.signature);
    if (name === 'reserve') for (const item of body.items) cart.set(item.sku, item.quantity);
    if (name === 'restock') {
      $('restock').elements.sku.value = decodeURIComponent(path.split('/')[2]);
      $('restock').elements.quantity.value = body.quantity;
    }
  }
  notice('An unfinished request was restored. Retry it to check its outcome.');
}
async function mutation(name, path, body) {
  // Retain a request key across ambiguous outcomes; never silently issue a second mutation.
  const signature = JSON.stringify([path, body]);
  let entry = pending.get(name);
  if (entry && entry.signature !== signature) throw new Error('Retry the previous request with its original values before changing it.');
  if (!entry) { entry = {signature, key:crypto.randomUUID()}; pending.set(name, entry); }
  // Persist before sending. If storage is unavailable, do not risk an ambiguous write.
  savePending();
  try {
    const result = await api(path, {method:'POST', body, key:entry.key});
    pending.delete(name);
    try { savePending(); } catch (error) { pending.set(name, entry); throw error; }
    return result;
  } catch (error) {
    // An expired session must never discard an earlier ambiguous mutation.
    if (user && error instanceof ApiError && [400,404,409,422].includes(error.status)) {
      pending.delete(name);
      try { savePending(); } catch (storageError) { pending.set(name, entry); throw storageError; }
    }
    throw error;
  }
}
async function run(fn) {
  if (busy) { notice('Another operation is in progress.'); return; }
  busy = true; notice(''); document.body.setAttribute('aria-busy','true');
  try { await fn(); } catch (error) { notice(error.message || 'Unexpected error.', true); }
  finally { busy = false; document.body.removeAttribute('aria-busy'); renderCart(); }
}
function onSubmit(id, fn) { $(id).addEventListener('submit', event => { event.preventDefault(); const values = Object.fromEntries(new FormData(event.currentTarget)); run(() => fn(values)); }); }
function onClick(id, fn) { $(id).addEventListener('click', () => run(fn)); }
function showView(name) {
  if (name === 'administration' && user?.role !== 'admin') return;
  const views = {inventory:'inventory-view', reservations:'reservations-view', administration:'admin'};
  for (const [view, id] of Object.entries(views)) $(id).hidden = view !== name;
  for (const button of document.querySelectorAll('[data-view]')) {
    if (button.dataset.view === name) button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  }
  $('breadcrumb').textContent = 'Workspace / ' + name[0].toUpperCase() + name.slice(1);
}
for (const button of document.querySelectorAll('[data-view]')) {
  button.addEventListener('click', () => {
    if (busy) { notice('Another operation is in progress.'); return; }
    showView(button.dataset.view);
  });
}
function resetSession() {
  token = null; user = null; cart.clear(); pending.clear(); productsAfter = ordersAfter = movementSku = ''; movementAfter = 0;
  for (const id of ['catalog','orders','order-detail','movements','cart']) $(id).replaceChildren();
  for (const id of ['login','lookup','create','restock','history']) $(id).reset();
  $('signin').hidden = false; $('workspace').hidden = $('admin').hidden = $('admin-nav').hidden = $('logout').hidden = $('next-movements').hidden = true; $('identity').textContent = ''; $('new-product').hidden = true;
}
async function enterWorkspace(result) {
  token = result.access_token;
  try { user = await api('/auth/me'); } catch (error) { resetSession(); throw error; }
  $('login').reset(); $('identity').textContent = review ? 'Sample inventory · temporary administrator' : `${user.email} · ${user.role}`; $('signin').hidden = true; $('workspace').hidden = $('logout').hidden = false; $('admin-nav').hidden = $('new-product').hidden = user.role !== 'admin'; showView('inventory');
  restorePending();
  await loadProducts(''); await loadOrders('');
}
onSubmit('login', async values => {
  if (!review) await enterWorkspace(await api('/auth/login', {method:'POST', body:values}));
});
onClick('review-start', async () => {
  if (review) await enterWorkspace(await api('/session', {method:'POST'}));
});
onClick('logout', async () => { await api('/auth/logout', {method:'POST'}); resetSession(); notice('Signed out.'); });
async function loadProducts(after = '') {
  const products = await api(`/products?limit=20&after=${encodeURIComponent(after)}`);
  const rows = [];
  for (const product of products) {
    const row = element('tr'), name = element('td', product.name), qty = element('input');
    name.append(element('small', product.sku)); qty.type = 'number'; qty.min = '1'; qty.max = String(Math.max(1, product.stock)); qty.value = '1'; qty.setAttribute('aria-label', `Quantity for ${product.sku}`);
    const quantity = element('td'); quantity.append(qty); const action = element('td');
    const add = button('Add', () => {
      if (pending.has('reserve')) throw new Error('Retry the pending reservation first.');
      const n = Number(qty.value), total = (cart.get(product.sku) || 0) + n;
      if (!qty.checkValidity() || !Number.isInteger(n) || n < 1 || total > product.stock) throw new Error('Quantity exceeds available stock.');
      if (!cart.has(product.sku) && cart.size >= 50) throw new Error('A reservation supports at most 50 products.');
      cart.set(product.sku, total); renderCart();
    }); add.disabled = product.stock === 0; action.append(add); row.append(name, element('td', String(product.stock)), quantity, action); rows.push(row);
  }
  if (!rows.length) { const row = element('tr'), cell = element('td', 'No products on this page.'); cell.colSpan = 4; row.append(cell); rows.push(row); }
  $('catalog').replaceChildren(...rows); $('catalog-count').textContent = `${products.length} products`; productsAfter = products.at(-1)?.sku || after; $('next-products').disabled = products.length < 20;
}
for (const id of ['refresh','first-products']) onClick(id, () => loadProducts(''));
onClick('next-products', () => loadProducts(productsAfter));
onClick('new-product', () => { if (user?.role === 'admin') { showView('administration'); $('create').elements.sku.focus(); } });
function renderCart() {
  const rows = [];
  for (const [sku, quantity] of cart) {
    const row = element('div'); row.className = 'line'; const remove = button('Remove', () => { if (!pending.has('reserve')) cart.delete(sku); }); remove.disabled = pending.has('reserve'); remove.setAttribute('aria-label', `Remove ${sku}`); row.append(element('span', `${sku} × ${quantity}`), remove); rows.push(row);
  }
  $('cart').replaceChildren(...(rows.length ? rows : [element('p','No products selected.')])); $('cart-count').textContent = `${cart.size} products`; $('cart-units').textContent = String([...cart.values()].reduce((total, quantity) => total + quantity, 0)); $('reserve').disabled = !cart.size; $('reserve').textContent = pending.has('reserve') ? 'Retry reservation' : 'Reserve inventory';
}
onClick('reserve', async () => {
  const items = [...cart].map(([sku, quantity]) => ({sku, quantity}));
  const order = await mutation('reserve','/orders',{items}); cart.clear(); showOrder(order); showView('reservations'); notice('Reservation recorded.'); await loadProducts(''); await loadOrders('');
});
function orderCard(order) {
  const card = element('article'); card.className = 'order'; card.dataset.status = order.expired_at ? 'expired' : order.status; card.append(element('strong', order.expired_at ? 'Expired' : order.status === 'reserved' ? 'Reserved' : 'Cancelled'), element('p',order.id), element('p',order.items.map(item => `${item.sku} × ${item.quantity}`).join(' · ')));
  if (order.expires_at && order.status === 'reserved') card.append(element('p',`Expires ${new Date(order.expires_at * 1000).toLocaleString()}`));
  if (order.status === 'reserved') card.append(button('Cancel reservation', async () => { const result = await api(`/orders/${encodeURIComponent(order.id)}/cancel`, {method:'POST'}); showOrder(result); notice('Reservation cancelled.'); await loadProducts(''); await loadOrders(''); }));
  return card;
}
function showOrder(order) { $('order-detail').replaceChildren(orderCard(order)); }
async function loadOrders(after = '') {
  const orders = await api(`/orders?limit=10&after=${encodeURIComponent(after)}`); $('orders').replaceChildren(...(orders.length ? orders.map(orderCard) : [element('p','No reservations on this page.')])); ordersAfter = orders.at(-1)?.id || after; $('next-orders').disabled = orders.length < 10;
}
for (const id of ['refresh-orders','first-orders']) onClick(id, () => loadOrders(''));
onClick('next-orders', () => loadOrders(ordersAfter));
onSubmit('lookup', async values => showOrder(await api(`/orders/${encodeURIComponent(values.id.trim())}`)));
onSubmit('create', async values => { await api('/products',{method:'POST',body:{sku:values.sku,name:values.name,stock:Number(values.stock)}}); $('create').reset(); notice('Product created.'); await loadProducts(''); });
onSubmit('restock', async values => { await mutation('restock',`/products/${encodeURIComponent(values.sku)}/restock`,{quantity:Number(values.quantity)}); $('restock').reset(); notice('Stock replenished.'); await loadProducts(''); });
async function loadMovements(sku, after = 0) {
  const movements = await api(`/products/${encodeURIComponent(sku)}/movements?limit=50&after=${after}`); movementSku = sku; movementAfter = movements.at(-1)?.id || after;
  const table = element('table'), head = element('thead'), header = element('tr'); for (const title of ['Type','Change','Date','Reservation']) header.append(element('th',title)); head.append(header); table.append(head); const body = element('tbody');
  for (const m of movements) { const row = element('tr'); for (const value of [m.kind,String(m.delta),new Date(m.created_at*1000).toLocaleString(),m.order_id || '—']) row.append(element('td',value)); body.append(row); } table.append(body);
  $('movements').replaceChildren(element('h3',`Movements · ${sku}`), movements.length ? table : element('p','No movements on this page.')); $('next-movements').hidden = movements.length < 50;
}
onSubmit('history', values => loadMovements(values.sku)); onClick('next-movements', () => loadMovements(movementSku,movementAfter));
renderCart();
