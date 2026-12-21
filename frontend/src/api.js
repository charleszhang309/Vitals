import { getLocale, t } from './i18n/messages.js';

export function httpUrl(path) {
  return new URL(path, `${window.location.protocol}//${window.location.host}`);
}

export function metricsUrl() {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/ws/metrics`;
}

let pairedProof;
// URL.hostname has already canonicalized numeric IPv4 and IPv6 literals.
export function isLoopbackHostname(hostname) {
  return hostname === '[::1]' || /^127(?:\.\d{1,3}){3}$/.test(hostname);
}
const proofKey = 'vitals.hostProof';
function proofStorageChanged(event) {
  if (event.key !== proofKey || !event.newValue || event.url && new URL(event.url).origin !== pairedProof.origin) return;
  // Verify the event against local storage on the next readable request.
  pairedProof.replacement = event;
}
export function rememberHostProof(origin, proof) {
  window.removeEventListener('storage', proofStorageChanged);
  pairedProof = { origin, proof, persisted: false };
  try {
    localStorage.setItem(proofKey, proof);
    pairedProof.persisted = true;
  } catch {
    // A readable old proof must not supersede the newly redeemed one.
    try { pairedProof.previous = localStorage.getItem(proofKey); }
    catch { window.addEventListener('storage', proofStorageChanged); }
  }
}

export function requestTimeout(body) {
  if (!(body instanceof Blob || body instanceof FormData)) return 30_000;
  const bytes = body instanceof Blob ? body.size : Array.from(body.values()).reduce((sum, part) => sum + (part.size ?? 0), 0);
  // Allow a 1 Mbit/s transfer plus processing time, within the browser timer range.
  return Math.min(2 ** 31 - 1, 180_000 + Math.ceil(bytes / 125));
}

export async function request(path, options = {}, read = (response) => response.status === 204 ? null : response.json()) {
  const { signal, timeoutMs = requestTimeout(options.body), ...init } = options;
  const headers = new Headers(init.headers);
  if (!headers.has('Accept-Language')) headers.set('Accept-Language', getLocale());
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener('abort', cancel, { once: true });
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    let response;
    try {
      const url = httpUrl(path);
      let proof;
      if (url.origin === window.location.origin && isLoopbackHostname(url.hostname)) {
        const paired = pairedProof?.origin === url.origin ? pairedProof : null;
        proof = paired?.proof;
        try {
          const stored = localStorage.getItem(proofKey);
          if (!paired || paired.persisted) proof = stored;
          else if (stored && ((paired.previous !== undefined && stored !== paired.previous)
              || (paired.replacement?.storageArea === localStorage && paired.replacement.newValue === stored))) {
            proof = stored;
            pairedProof = { origin: url.origin, proof, persisted: true };
            window.removeEventListener('storage', proofStorageChanged);
          } else if (paired.previous === undefined) {
            paired.previous = stored;
          }
        } catch { /* Keep the in-memory proof. */ }
      }
      if (proof) headers.set('X-Vitals-Host-Proof', proof);
      response = await fetch(url, { cache: 'no-store', ...init, ...(proof && { mode: 'same-origin', redirect: 'error' }), headers, signal: controller.signal });
    } catch (error) {
      if (controller.signal.aborted) throw error;
      throw new Error(t('无法连接控制中心，请检查网络后重试。'));
    }
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      if (!controller.signal.aborted && response.status === 403 && body?.code === 'host_only') {
        const method = (init.method ?? 'GET').toUpperCase();
        window.dispatchEvent(new CustomEvent('vitals:host-only', { detail: { write: !['GET', 'HEAD'].includes(method) } }));
      }
      const detail = typeof body?.detail === 'string' ? t(body.detail) : t('请求失败（{p1}）', { p1: response.status });
      const failure = Object.assign(new Error(detail), { status: response.status, detail: body?.detail, code: body?.code });
      if (response.status === 409 && body?.task && path.startsWith('/api/codex-tasks/')) failure.task = body.task;
      throw failure;
    }
    return await read(response);
  } catch (error) {
    if (signal?.aborted) throw new DOMException(t('请求已取消。'), 'AbortError');
    if (controller.signal.aborted) throw new Error(t('控制中心响应超时，请稍后重试。'));
    throw error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', cancel);
  }
}

export function postJson(path, payload) {
  return sendJson('POST', path, payload);
}

export function sendJson(method, path, payload, options) {
  return request(path, {
    ...options,
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}
