import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useFocusTimer } from '../src/useFocusTimer.js';

const idle = { state: 'idle', started_at: null, duration_s: 900, remaining_s: 900,
  label: null, revision: 0, updated_by: null };
const running = { ...idle, state: 'running', started_at: '2026-12-01T12:00:00Z', revision: 1, updated_by: 'web' };
const paused = { ...running, state: 'paused', revision: 2, remaining_s: 855 };
const key = 'vitals-focus-timer';
const id = 'af94410a-dab9-4d4d-b507-c074f1012384';
const response = (value, status = 200) => Response.json(value, { status });

beforeEach(() => localStorage.clear());

it.each([409, 422, 503])('keeps the local session on %i and retries with the latest revision', async status => {
  const saved = JSON.stringify({ id, minutes: 15, deadline: Date.now() + 900000 });
  localStorage.setItem(key, saved);
  const fetch = vi.fn()
    .mockResolvedValueOnce(response(idle))
    .mockResolvedValueOnce(response({ detail: { ...running, label: 'Hub session' } }, status))
    .mockResolvedValueOnce(response({ ...idle, revision: 2 }))
    .mockResolvedValueOnce(response({ ...running, revision: 3 }));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.label).toBe('Hub session'));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(localStorage.getItem(key)).toBe(saved);
  expect(result.current.available).toBe(status === 409);
  act(() => result.current.retry());
  await waitFor(() => expect(localStorage.getItem(key)).toBeNull());
  expect(result.current.available).toBe(true);
  expect(JSON.parse(fetch.mock.calls[3][1].body)).toMatchObject({ session_id: id, revision: 2 });
});

it.each([id, 'aaaaaaaa-1111-2222-3333-444444444444'])('matches duplicate import acknowledgement by UUID (%s)', async ack => {
  const saved = JSON.stringify({ id, minutes: 15, deadline: Date.now() + 900000 });
  localStorage.setItem(key, saved);
  const fetch = vi.fn().mockResolvedValueOnce(response(idle))
    .mockResolvedValueOnce(response({ detail: { ...paused, imported_session_id: ack } }, 409));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.paused).toBe(true));
  expect(result.current.available).toBe(true);
  expect(localStorage.getItem(key)).toBe(ack === id ? null : saved);
});

it('can await Start then Pause through the same control callback before React rerenders', async () => {
  let confirm;
  const fetch = vi.fn().mockResolvedValueOnce(response(idle))
    .mockImplementationOnce(() => new Promise(resolve => { confirm = resolve; }))
    .mockResolvedValueOnce(response(paused));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.available).toBe(true));
  const { control, toggle } = result.current;
  await act(async () => {
    const first = control('start', 15);
    await expect(toggle()).rejects.toThrow();
    confirm(response(running));
    expect(await first).toEqual(running);
    expect(await control('pause')).toEqual(paused);
  });
  expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual({ action: 'pause', revision: 1 });
});

it.each([[15, 'resume'], [45, 'start']])('uses one revision-checked PUT for a %i-minute paused start', async (minutes, action) => {
  const winner = { ...running, duration_s: minutes * 60, remaining_s: action === 'resume' ? 855 : minutes * 60, revision: 3 };
  const fetch = vi.fn().mockResolvedValueOnce(response(paused)).mockResolvedValueOnce(response(winner));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.available).toBe(true));
  await act(async () => expect(await result.current.control('start', minutes)).toEqual(winner));
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual(
    action === 'resume' ? { action, revision: 2 } : { action, revision: 2, duration_s: 2700 });
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('rejects after adopting a conflict, rolls back on network failure, and rejects offline controls', async () => {
  const fetch = vi.fn().mockResolvedValueOnce(response(idle))
    .mockResolvedValueOnce(response({ detail: paused }, 409)).mockRejectedValueOnce(new Error());
  vi.stubGlobal('fetch', fetch);
  const { result, rerender } = renderHook(connection => useFocusTimer(connection), { initialProps: 'online' });
  await waitFor(() => expect(result.current.available).toBe(true));
  const { reset, toggle, control } = result.current;
  await act(async () => {
    expect(await reset()).toEqual(idle);
    await expect(toggle()).rejects.toMatchObject({ status: 409 });
  });
  expect(result.current.paused).toBe(true);
  await act(async () => {
    await expect(reset()).rejects.toThrow();
    await expect(control('start')).rejects.toThrow();
  });
  expect(result.current.available).toBe(false);
  expect(result.current.paused).toBe(true);
  rerender('offline');
  await expect(reset()).rejects.toThrow();
  await expect(toggle()).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(3);
});
