import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { useFocusTimer } from '../src/useFocusTimer.js';
import { useTelemetry } from '../src/useTelemetry.js';

const running = { state: 'running', revision: 1, duration_s: 1800, remaining_s: 1200 };
const paused = { ...running, state: 'paused', revision: 2 };
const focus = () => window.dispatchEvent(new Event('focus'));
const metric = (revision) => ({ cpu: {}, memory: {}, gpus: [], timestamp: new Date().toISOString(),
  focus_revision: revision });

it('controls a running timer over Serve HTTPS while WSS is unavailable', async () => {
  const origin = 'https://hub.example.ts.net';
  vi.stubGlobal('location', new URL(origin));
  const socket = vi.fn(function () { throw new Error('upgrade unavailable'); });
  vi.stubGlobal('WebSocket', socket);
  let snapshot = { ...running, duration_s: 1500 };
  const reads = vi.fn();
  const writes = [];
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    expect(url.href).toBe(origin + '/api/focus/timer');
    expect(init.headers.has('X-Vitals-Host-Proof')).toBe(false);
    expect(init.headers.has('Authorization')).toBe(false);
    if (init.method === 'PUT') {
      const { action, revision } = JSON.parse(init.body);
      expect(revision).toBe(snapshot.revision);
      writes.push(action);
      snapshot = { ...snapshot, revision: revision + 1,
        state: { start: 'running', pause: 'paused', resume: 'running', stop: 'idle' }[action] };
    } else reads();
    return Response.json(snapshot);
  }));
  const { result, rerender } = renderHook(info => {
    const { connection, socketUnavailable } = useTelemetry();
    return useFocusTimer(connection, socketUnavailable ? info : null);
  }, { initialProps: null });
  expect(socket).toHaveBeenCalledWith('wss://hub.example.ts.net/ws/metrics');
  expect(result.current.unsynced).toBe(true);
  const info = { host_session: false, focus_revision: 1 };
  await act(async () => rerender(info));
  expect(result.current.available && result.current.running).toBe(true);
  for (const action of ['pause', 'toggle', 'reset', 'start']) {
    await act(async () => result.current.control(action, 25));
  }
  expect(writes).toEqual(['pause', 'resume', 'stop', 'start']);
  await act(async () => { vi.advanceTimersByTime(20000); rerender({ ...info }); });
  expect(reads).toHaveBeenCalledTimes(1);
  snapshot = { ...snapshot, state: 'paused', revision: snapshot.revision + 1 };
  await act(async () => rerender({ ...info, focus_revision: snapshot.revision }));
  expect(result.current.paused).toBe(true);
  expect(reads).toHaveBeenCalledTimes(2);
  snapshot = { ...snapshot, state: 'idle', revision: snapshot.revision + 1 };
  await act(async () => window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true })));
  expect(result.current.paused).toBe(false);
  expect(reads).toHaveBeenCalledTimes(3);
});

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers();
});
afterEach(() => vi.useRealTimers());

async function client() {
  const sockets = [];
  class Socket {
    static OPEN = 1;
    static CLOSING = 2;
    readyState = 0;
    constructor() { sockets.push(this); }
    open() { this.readyState = 1; this.onopen(); }
    frame(value) { this.onmessage({ data: JSON.stringify(value) }); }
    send() {}
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('WebSocket', Socket);
  const get = vi.fn(async () => Response.json(paused))
    .mockResolvedValueOnce(Response.json(running));
  vi.stubGlobal('fetch', get);
  const { result } = renderHook(() => useFocusTimer(useTelemetry().connection));
  await act(async () => sockets[0].open());
  expect(result.current.running).toBe(true);
  expect(get).toHaveBeenCalledTimes(1);
  return { result, get, sockets };
}

it('repairs a missed pause on focus while ordinary metrics keep the socket fresh', async () => {
  const { result, get, sockets } = await client();
  act(() => sockets[0].frame(metric()));
  expect(get).toHaveBeenCalledTimes(1);
  await act(async () => focus());
  expect(result.current.paused).toBe(true);
  expect(get).toHaveBeenCalledTimes(2);
  expect(sockets).toHaveLength(1);
});

it('keeps a confirmed push usable when the initial timer GET fails late', async () => {
  let reject;
  vi.stubGlobal('fetch', vi.fn(() => new Promise((_resolve, fail) => { reject = fail; })));
  const { result } = renderHook(() => useFocusTimer('online'));
  await act(async () => window.dispatchEvent(new CustomEvent('vitals-focus-timer', {
    detail: { type: 'focus_timer', ...running },
  })));
  expect(result.current.available).toBe(true);
  await act(async () => reject(new Error('connection interrupted')));
  expect(result.current.running && result.current.available).toBe(true);
});

it('marks the hidden window unsynced and shares one GET for visibility, open and focus', async () => {
  const { result, get, sockets } = await client();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  expect(result.current.unsynced).toBe(true);
  expect(sockets[0].readyState).toBe(3);
  hidden.mockReturnValue(false);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  act(focus);
  await act(async () => sockets[1].open());
  await act(async () => focus());
  expect(result.current.unsynced).toBe(false);
  expect(result.current.paused).toBe(true);
  expect(get).toHaveBeenCalledTimes(2);
});

it('keeps a newer push when a slow return GET resolves and does no idle fetching', async () => {
  const { result, get, sockets } = await client();
  let resolve;
  get.mockImplementationOnce(() => new Promise(done => { resolve = done; }));
  act(focus);
  act(() => sockets[0].frame({ type: 'focus_timer', ...running, revision: 3, label: 'Resumed' }));
  await act(async () => resolve(Response.json(paused)));
  expect(result.current.label).toBe('Resumed');
  expect(result.current.running).toBe(true);
  // Keep the watchdog satisfied while advancing past multiple sampling intervals.
  for (let i = 0; i < 6; i++) {
    act(() => { vi.advanceTimersByTime(10_000); sockets[0].frame(metric(3)); });
  }
  expect(sockets).toHaveLength(1);
  expect(get).toHaveBeenCalledTimes(2);
});

it('repairs a continuously visible window once for repeated newer metrics revisions', async () => {
  const { result, get, sockets } = await client();
  const frame = rev => sockets[0].frame(metric(rev));
  act(() => frame(1));
  expect(get).toHaveBeenCalledTimes(1);
  await act(async () => { frame(2); frame(2); });
  act(() => frame(2));
  expect(result.current.paused).toBe(true);
  expect(get).toHaveBeenCalledTimes(2);
});

it('checks a stale socket immediately on focus and fetches once on replacement', async () => {
  const { result, get, sockets } = await client();
  vi.setSystemTime(Date.now() + 30_000);
  act(focus);
  expect(sockets[0].readyState).toBe(3);
  expect(result.current.unsynced).toBe(true);
  await act(async () => sockets[1].open());
  expect(result.current.paused).toBe(true);
  expect(get).toHaveBeenCalledTimes(2);
});

it('retries an unconfirmed revision on existing frames after a failed repair', async () => {
  const { result, get, sockets } = await client();
  get.mockRejectedValueOnce(new Error('temporarily offline'));
  await act(async () => sockets[0].frame(metric(2)));
  expect(result.current.unsynced).toBe(true);
  act(() => sockets[0].frame(metric(2)));
  expect(get).toHaveBeenCalledTimes(2);
  act(() => vi.advanceTimersByTime(1100));
  await act(async () => sockets[0].frame(metric(2)));
  expect(result.current.paused).toBe(true);
  expect(result.current.unsynced).toBe(false);
});

it('reanchors an unchanged running revision after a viewer clock correction', async () => {
  const { result, get } = await client();
  vi.setSystemTime(Date.now() + 15000);
  get.mockResolvedValueOnce(Response.json({ ...running, remaining_s: 1188 }));
  await act(async () => focus());
  expect(result.current.remaining).toBe(1188000);
});

it('retries a failed focus GET on a previously confirmed revision', async () => {
  const { result, get, sockets } = await client();
  const frame = () => sockets[0].frame(metric(1));
  act(frame);
  let reject;
  get.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail; }));
  act(focus);
  act(frame);
  await act(async () => reject(new Error('offline')));
  expect(result.current.unsynced).toBe(true);
  act(frame);
  expect(get).toHaveBeenCalledTimes(2);
  act(() => vi.advanceTimersByTime(1100));
  get.mockResolvedValueOnce(Response.json(running));
  await act(async () => { frame(); frame(); });
  expect(result.current.unsynced).toBe(false);
  expect(get).toHaveBeenCalledTimes(3);
});

it.each([1200, 1195, 1190])('keeps an accurate deadline when a slow foreground GET sampled %s seconds', async sampled => {
  const { result, get } = await client();
  let done;
  get.mockImplementationOnce(() => new Promise(resolve => { done = resolve; }));
  act(focus);
  act(() => vi.advanceTimersByTime(10000));
  expect(result.current.remaining).toBe(1190000);
  await act(async () => done(Response.json({ ...running, remaining_s: sampled })));
  expect(result.current.remaining).toBe(1190000);
  expect(JSON.parse(localStorage.getItem('vitals-focus-snapshot')).deadline).toBe(Date.now() + 1190000);
  expect(get).toHaveBeenCalledTimes(2);
});

it('allows a same-revision read to correct a countdown that is too far ahead', async () => {
  const { result, get } = await client();
  get.mockResolvedValueOnce(Response.json({ ...running, remaining_s: 1210 }));
  await act(async () => focus());
  expect(result.current.remaining).toBe(1210000);
});

it.each([['same', 40000], ['different', 50000]])('uses the restored deadline only for the %s run on reload', async (run, expected) => {
  const snapshot = { ...running, remaining_s: 50, started_at: '2026-12-01T12:00:00Z' };
  localStorage.setItem('vitals-focus-snapshot', JSON.stringify({ ...snapshot, deadline: Date.now() + 50000 }));
  let reply;
  vi.stubGlobal('fetch', vi.fn(() => new Promise(resolve => { reply = resolve; })));
  const { result } = renderHook(() => useFocusTimer('online'));
  act(() => vi.advanceTimersByTime(10000));
  expect(result.current.remaining).toBe(40000);
  await act(async () => reply(Response.json({ ...snapshot,
    started_at: run === 'same' ? snapshot.started_at : '2026-12-02T12:00:00Z' })));
  expect(result.current.remaining).toBe(expected);
  expect(result.current.available).toBe(true);
});

it('preserves the live countdown through a delayed GET on a replacement foreground connection', async () => {
  const { result, get, sockets } = await client();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  hidden.mockReturnValue(false);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  let done;
  get.mockImplementationOnce(() => new Promise(resolve => { done = resolve; }));
  act(() => sockets[1].open());
  act(() => vi.advanceTimersByTime(10000));
  await act(async () => done(Response.json(running)));
  expect(result.current.remaining).toBe(1190000);
  expect(result.current.unsynced).toBe(false);
});

it('uses elapsed time between reconciliations despite a wall clock jump', async () => {
  const { result } = await client();
  const start = result.current.remaining;
  vi.setSystemTime(Date.now() - 600000);
  act(() => vi.advanceTimersByTime(1000));
  expect(result.current.remaining).toBe(start - 1000);
});

it('migrates an idle local preset without starting a hub session', () => {
  localStorage.setItem('vitals-focus-timer', JSON.stringify({ minutes: 45, deadline: null, id: null }));
  const { result } = renderHook(() => useFocusTimer('offline'));
  expect(result.current.minutes).toBe(45);
  expect(localStorage.getItem('vitals-focus-idle-minutes')).toBe('45');
});

it('imports a paused legacy session with millisecond precision', async () => {
  const id = 'cccec3ed-07e5-417b-8f08-dcc3b74ae4d6';
  localStorage.setItem('vitals-focus-timer', JSON.stringify({ id, minutes: 30, remaining: 82345, deadline: null, label: 'Read' }));
  const get = vi.fn(async (_url, options) => {
    if (options.method !== 'PUT') return Response.json({ ...running, state: 'idle' });
    expect(JSON.parse(options.body)).toMatchObject({ session_id: id, deadline: null, remaining_s: 82.345, label: 'Read' });
    return Response.json({ ...paused, remaining_s: 82.345 });
  });
  vi.stubGlobal('fetch', get);
  const { result } = renderHook(() => useFocusTimer('online'));
  await act(async () => {});
  expect(result.current.paused).toBe(true);
  expect(localStorage.getItem('vitals-focus-timer')).toBeNull();
});
