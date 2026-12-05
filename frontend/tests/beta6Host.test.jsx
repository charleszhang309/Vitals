import { afterEach, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const render = vi.hoisted(() => vi.fn());
vi.mock('react-dom/client', () => ({ createRoot: () => ({ render }) }));
vi.mock('../src/App.jsx', () => ({ default: () => null }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  vi.resetModules();
  render.mockClear();
  delete window.__vitalsHostPairing;
});

it('scrubs only the host fragment and finishes the same-origin exchange before rendering', async () => {
  const location = new URL('http://127.0.0.1:3993/?view=deck#host=fixture&tab=one');
  vi.stubGlobal('location', location);
  const replace = vi.spyOn(history, 'replaceState').mockImplementation(() => {});
  let finish;
  const fetch = vi.fn(() => new Promise(resolve => { finish = resolve; }));
  vi.stubGlobal('fetch', fetch);
  await import('../src/main.jsx');
  expect(replace).not.toHaveBeenCalled();
  expect(fetch).toHaveBeenCalledWith('/api/host/session', expect.objectContaining({
    method: 'POST', mode: 'same-origin', credentials: 'include', redirect: 'error',
    body: JSON.stringify({ code: 'fixture' }),
  }));
  expect(render).not.toHaveBeenCalled();
  finish(new Response(null, { status: 204 }));
  await vi.waitFor(() => expect(render).toHaveBeenCalledOnce());
  expect(replace).toHaveBeenCalledOnce();
  expect(replace.mock.calls[0][2].href).toBe('http://127.0.0.1:3993/?view=deck#tab=one');
  expect(replace.mock.invocationCallOrder[0]).toBeLessThan(render.mock.invocationCallOrder[0]);
});

it('discards a host fragment copied to a remote dashboard without sending it', async () => {
  vi.stubGlobal('location', new URL('https://hub.test/#host=fixture'));
  vi.spyOn(history, 'replaceState').mockImplementation(() => {});
  const fetch = vi.fn();
  vi.stubGlobal('fetch', fetch);
  await import('../src/main.jsx');
  expect(fetch).not.toHaveBeenCalled();
  expect(render).toHaveBeenCalledOnce();
});

it('runs one desktop pairing worker per document and stops after three failed attempts', async () => {
  vi.useFakeTimers();
  const invoke = vi.fn().mockResolvedValue('one-time-code');
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/'));
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 403 }));
  vi.stubGlobal('fetch', fetch);
  const script = readFileSync(resolve('../desktop/src-tauri/src/host_session.js'), 'utf8');
  window.eval(script);
  window.eval(script);
  await vi.runAllTimersAsync();
  expect(invoke.mock.calls).toEqual(Array.from({ length: 3 }, () => ['request_host_code']));
  expect(fetch).toHaveBeenCalledTimes(3);
});
