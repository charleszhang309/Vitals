import { getLocale, t } from './i18n/messages.js';

export function httpUrl(path) {
  return new URL(path, `${window.location.protocol}//${window.location.host}`);
}

export function metricsUrl() {
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/ws/metrics`;
}

export async function request(path, options = {}, read = (response) => response.status === 204 ? null : response.json()) {
  const isUpload = options.body instanceof FormData || options.body instanceof Blob;
  const { signal, timeoutMs = isUpload ? 180_000 : 30_000, ...init } = options;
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
      if (url.origin === window.location.origin && ['127.0.0.1', '[::1]'].includes(url.hostname)) {
        try { proof = localStorage.getItem('vitals.hostProof'); } catch { /* Storage can be disabled. */ }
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
      throw Object.assign(new Error(detail), { status: response.status, detail: body?.detail, code: body?.code });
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
