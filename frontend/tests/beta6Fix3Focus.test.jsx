import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useFocusTimer } from '../src/useFocusTimer.js';
import { FocusDetails } from '../src/FocusControls.jsx';
import { setLocale } from '../src/i18n/messages.js';

const key = 'vitals-focus-timer';
const id = 'ff465221-14cc-4d66-b12f-543030d2b21f';
const path = '/api/focus/timer';
const paused = { state: 'paused', revision: 8, started_at: '2026-12-01T12:00:00Z',
  duration_s: 1800, remaining_s: 750, label: 'Hub session', updated_by: 'web' };
const resumed = { ...paused, state: 'running', revision: 9 };
const idle = { ...resumed, state: 'idle', revision: 10, started_at: null, remaining_s: 1800, label: null };
const imported = { ...resumed, revision: 11, duration_s: 900, remaining_s: 300, label: 'Legacy session' };
const response = (body, status = 200) => Response.json(body, { status });
const push = detail => window.dispatchEvent(new CustomEvent('vitals-focus-timer', { detail }));
let saved;

beforeEach(() => {
  localStorage.clear();
  saved = JSON.stringify({ id, minutes: 15, deadline: Date.now() + 300000, label: imported.label });
  localStorage.setItem(key, saved);
});

it('resumes a different paused hub session and imports the retained record once on idle', async () => {
  let acknowledge;
  const fetch = vi.fn()
    .mockResolvedValueOnce(response(paused))
    .mockResolvedValueOnce(response({ detail: paused }, 409))
    .mockResolvedValueOnce(response(resumed))
    .mockImplementationOnce(() => new Promise(resolve => { acknowledge = resolve; }));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.available).toBe(true));
  expect(result.current.paused).toBe(true);
  expect(result.current.label).toBe(paused.label);
  await act(async () => expect(await result.current.toggle()).toEqual(resumed));
  const [url, init] = fetch.mock.calls[2];
  expect([url.pathname, init.method, JSON.parse(init.body)]).toEqual([path, 'PUT', { action: 'resume', revision: 8 }]);
  expect(localStorage.getItem(key)).toBe(saved);
  act(() => { push(idle); push(idle); push(paused); });
  expect(fetch).toHaveBeenCalledTimes(4);
  const [migrationUrl, migration] = fetch.mock.calls[3];
  expect([migrationUrl.pathname, migration.method]).toEqual([path + '/migration', 'PUT']);
  expect(JSON.parse(migration.body)).toMatchObject({ session_id: id, revision: 10, label: imported.label });
  expect(localStorage.getItem(key)).toBe(saved);
  await act(async () => acknowledge(response(imported)));
  expect(result.current.label).toBe(imported.label);
  expect(localStorage.getItem(key)).toBeNull();
  act(() => push({ ...idle, revision: 12 }));
  expect(fetch).toHaveBeenCalledTimes(4);
});

it('uses a newer idle frame received while the first migration is in flight', async () => {
  let conflict;
  const fetch = vi.fn()
    .mockResolvedValueOnce(response(paused))
    .mockImplementationOnce(() => new Promise(resolve => { conflict = resolve; }))
    .mockResolvedValueOnce(response(imported));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  act(() => push(idle));
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => conflict(response({ detail: paused }, 409)));
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toMatchObject({ revision: idle.revision, session_id: id });
  expect(localStorage.getItem(key)).toBeNull();
  expect(result.current.label).toBe(imported.label);
});

it('retries on request while the hub is still paused and retains the record on another conflict', async () => {
  const fetch = vi.fn(async url => url.pathname === path
    ? response(paused) : response({ detail: paused }, 409));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.available).toBe(true));
  act(() => result.current.retry());
  await waitFor(() => expect(result.current.available).toBe(true));
  expect(fetch.mock.calls.map(([url]) => url.pathname)).toEqual([path, path + '/migration', path, path + '/migration']);
  expect(localStorage.getItem(key)).toBe(saved);
});

it('coalesces same-revision idle pushes during backoff and never polls after a failed import', async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(response(paused))
    .mockResolvedValueOnce(response({ detail: paused }, 409))
    .mockResolvedValueOnce(response({}, 503))
    .mockRejectedValueOnce(new TypeError('Network error'))
    .mockResolvedValueOnce(response(imported));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.available).toBe(true));
  vi.useFakeTimers();
  try {
    await act(async () => push(idle));
    expect(result.current).toMatchObject({ migrationPending: true, unsynced: false, available: true });
    expect(localStorage.getItem(key)).toBe(saved);
    act(() => { push(idle); push(idle); });
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(fetch).toHaveBeenCalledTimes(3);
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(fetch).toHaveBeenCalledTimes(4);
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(fetch).toHaveBeenCalledTimes(4);
    expect(localStorage.getItem(key)).toBe(saved);
    await act(async () => push(idle));
    expect(fetch).toHaveBeenCalledTimes(5);
    for (const [url, init] of fetch.mock.calls.slice(2)) {
      expect([url.pathname, init.method]).toEqual([path + '/migration', 'PUT']);
      expect(JSON.parse(init.body)).toMatchObject({ session_id: id, revision: idle.revision });
    }
    expect(result.current.migrationPending).toBe(false);
    expect(localStorage.getItem(key)).toBeNull();
  } finally { vi.useRealTimers(); }
});

it('lets the user retry immediately without disabling hub controls or duplicating the import', async () => {
  setLocale('en-US');
  let acknowledge;
  const fetch = vi.fn()
    .mockResolvedValueOnce(response(paused))
    .mockResolvedValueOnce(response({ detail: paused }, 409))
    .mockResolvedValueOnce(response({}, 503))
    .mockImplementationOnce(() => new Promise(resolve => { acknowledge = resolve; }));
  vi.stubGlobal('fetch', fetch);
  function Panel() {
    return <FocusDetails resource={{}} focus={useFocusTimer('online')} />;
  }
  render(<Panel />);
  const name = 'Earlier timer not synced · Retry';
  const retry = await screen.findByRole('button', { name });
  expect(screen.getByRole('button', { name: 'Resume' }).disabled).toBe(false);
  await act(async () => push(idle));
  fireEvent.click(retry);
  fireEvent.click(retry);
  act(() => push(idle));
  expect(fetch).toHaveBeenCalledTimes(4);
  const [url, init] = fetch.mock.calls[3];
  expect([url.pathname, init.method, JSON.parse(init.body).revision]).toEqual([path + '/migration', 'PUT', idle.revision]);
  expect(screen.getByRole('button', { name: 'Start focusing' }).disabled).toBe(false);
  expect(localStorage.getItem(key)).toBe(saved);
  await act(async () => acknowledge(response(imported)));
  expect(screen.queryByRole('button', { name })).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
});
