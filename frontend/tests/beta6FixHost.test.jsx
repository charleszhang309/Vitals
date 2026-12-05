import { readFileSync } from 'node:fs';
import { afterEach, expect, it, vi } from 'vitest';

const render = vi.hoisted(() => vi.fn());
vi.mock('react-dom/client', () => ({ createRoot: () => ({ render }) }));
vi.mock('../src/App.jsx', () => ({ default: () => null }));

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.resetModules();
  render.mockClear();
  delete window.__vitalsHostPairing;
});

function standalone() {
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/?view=deck#tab=one&host=fixture'));
  vi.stubGlobal('AbortSignal', {}); // Older WebKit has AbortController but no AbortSignal.timeout.
  return vi.spyOn(history, 'replaceState').mockImplementation(() => {});
}

it.each([[204, true], [403, true], [503, false], [429, false]])(
  'keeps the code pending and handles HTTP %s after redemption settles', async (status, remove) => {
    const replace = standalone();
    let finish;
    vi.stubGlobal('fetch', vi.fn(() => new Promise(resolve => { finish = resolve; })));
    await import('../src/main.jsx');
    expect(fetch).toHaveBeenCalledOnce();
    expect(replace).not.toHaveBeenCalled();
    expect(render).not.toHaveBeenCalled();
    finish(new Response(null, { status }));
    await vi.waitFor(() => expect(render).toHaveBeenCalledOnce());
    if (remove) expect(replace.mock.calls[0][2].href).toBe('http://127.0.0.1:3993/?view=deck#tab=one');
    else expect(replace).not.toHaveBeenCalled();
  },
);

it('aborts a stalled standalone attempt and keeps the link usable on reload', async () => {
  vi.useFakeTimers();
  const replace = standalone();
  let signal;
  vi.stubGlobal('fetch', vi.fn((_, init) => new Promise((_, reject) => {
    signal = init.signal;
    signal.addEventListener('abort', () => reject(new Error('timeout')));
  })));
  await import('../src/main.jsx');
  await vi.advanceTimersByTimeAsync(5000);
  expect(signal.aborted).toBe(true);
  expect(replace).not.toHaveBeenCalled();
  expect(render).toHaveBeenCalledOnce();
});

it('persists the paired origin proof and sends it only to that origin', async () => {
  standalone();
  const send = vi.fn().mockResolvedValueOnce(new Response(null, {
    status: 204, headers: { 'X-Vitals-Host-Proof': 'paired-proof' },
  })).mockImplementation(async () => Response.json({}));
  vi.stubGlobal('fetch', send);
  try {
    await import('../src/main.jsx');
    await vi.waitFor(() => expect(localStorage.getItem('vitals.hostProof')).toBe('paired-proof'));
    const { request } = await import('../src/api.js');
    await request('/api/system/info');
    await request('http://127.0.0.1:3994/api/system/info');
    const [, same, other] = send.mock.calls;
    expect(same[1].headers.get('X-Vitals-Host-Proof')).toBe('paired-proof');
    expect(same[1].redirect).toBe('error');
    expect(other[1].headers.has('X-Vitals-Host-Proof')).toBe(false);
  } finally { localStorage.removeItem('vitals.hostProof'); }
});

it('refreshes the desktop page after confirming the cookie even if the first info request fails', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('AbortSignal', {});
  const reload = vi.fn();
  vi.stubGlobal('location', { pathname: '/', reload });
  vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue('code') } });
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(null, { status: 204, headers: { 'X-Vitals-New-Session': '1' } }))
    .mockRejectedValueOnce(new Error('connection lost'))
    .mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(new Response(JSON.stringify({ host_session: true })));
  vi.stubGlobal('fetch', fetch);
  window.eval(readFileSync('../desktop/src-tauri/src/host_session.js', 'utf8'));
  await vi.runAllTimersAsync();
  expect(fetch.mock.calls.map(([path]) => path)).toEqual([
    '/api/host/session', '/api/system/info', '/api/host/session', '/api/system/info',
  ]);
  expect(reload).toHaveBeenCalledOnce();
  expect(vi.getTimerCount()).toBe(0);
});
