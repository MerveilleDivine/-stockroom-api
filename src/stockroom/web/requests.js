const errors = {demo_expired:'This sample session has ended. Start a new demo.', demo_capacity:'The sample workspace is busy. Please try again later.', demo_busy:'Another sample request is in progress.',reservation_quota_exceeded:'Reservation limit reached. Cancel or wait for existing reservations to expire.', insufficient_stock:'Not enough stock to reserve these quantities.', authentication_required:'Please sign in again.', invalid_credentials:'Email or password is incorrect.', order_not_found:'Reservation not found.', product_not_found:'Product not found.', sku_exists:'That SKU already exists.', duplicate_sku:'A product can appear only once.', stock_capacity_exceeded:'Inventory capacity exceeded.', idempotency_conflict:'The request key was already used for different data.', forbidden:'You do not have permission for this action.'};
export class ApiError extends Error { constructor(status, code) { super(errors[code] || (status === 422 ? 'Check the submitted values.' : status === 429 ? 'Too many requests. Try again shortly.' : status >= 500 ? 'Service unavailable. Retry shortly.' : 'Request could not be completed.')); this.status = status; } }
export function createClient(getToken, onUnauthorized, basePath = '') {
  return async function api(path, {method = 'GET', body, key} = {}) {
  const token = getToken();
  const headers = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (key) headers['Idempotency-Key'] = key;
  let response;
  try { response = await fetch(basePath + path, {method, headers, body: body === undefined ? undefined : JSON.stringify(body), cache:'no-store', credentials:'omit', redirect:'error', signal:AbortSignal.timeout(15000)}); }
  catch { throw new Error('Connection interrupted. Retry the same action to check its outcome.'); }
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    if (response.status === 401 && token) onUnauthorized();
    throw new ApiError(response.status, result.error);
  }
  return response.status === 204 ? null : response.json();
};
}

export function readPending(userId) {
  const saved = sessionStorage.getItem(`stockroom.pending.${userId}`);
  return saved ? JSON.parse(saved) : [];
}

export function writePending(userId, pending) {
  const key = `stockroom.pending.${userId}`;
  if (pending.size) sessionStorage.setItem(key, JSON.stringify([...pending]));
  else sessionStorage.removeItem(key);
}
