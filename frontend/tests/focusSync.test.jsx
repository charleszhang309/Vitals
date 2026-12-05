import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { FocusDetails } from '../src/FocusControls.jsx';
import { tileState } from '../src/deckTiles.jsx';
import { setLocale } from '../src/i18n/messages.js';
import { useFocusTimer } from '../src/useFocusTimer.js';
import { useTelemetry } from '../src/useTelemetry.js';

const idle = { state: 'idle', revision: 0, started_at: null, remaining_s: 1800, duration_s: 1800, label: null, updated_by: null };
const running = { ...idle, state: 'running', revision: 1, label: 'Before lunch', started_at: new Date().toISOString() };
const pushed = value => window.dispatchEvent(new CustomEvent('vitals-focus-timer', { detail: value }));
const json = (data, status = 200) => Response.json(data, { status });
const storageKey = 'vitals-focus-timer';

beforeEach(() => {
  localStorage.clear();
  setLocale('en-US');
});

it('updates optimistically, adopts a 409 winner, and ignores out-of-order snapshots', async () => {
  let respond;
  const fetch = vi.fn((url, init) => init.method === 'PUT'
    ? new Promise(resolve => { respond = resolve; })
    : Promise.resolve(json(idle)));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.unsynced).toBe(false));
  act(() => { void result.current.control('start', 25, 'My timer'); });
  expect(result.current.running).toBe(true);
  expect(result.current.busy).toBe(true);
  expect(result.current.label).toBe('My timer');
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ action: 'start', duration_s: 1500, revision: 0, label: 'My timer' });
  await act(async () => respond(json({ detail: running }, 409)));
  expect(result.current.label).toBe('Before lunch');
  const paused = { ...running, state: 'paused', remaining_s: 1400, revision: 2 };
  act(() => { pushed(paused); pushed(running); });
  expect(result.current.paused).toBe(true);
  expect(result.current.remaining).toBe(1_400_000);
  act(() => pushed({ ...idle, revision: 3, updated_by: 'timer' }));
  expect(result.current.completion).toBe(3);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('relays timer frames through the existing metrics socket without treating them as samples', async () => {
  let ws;
  class Socket {
    static OPEN = 1;
    constructor() { ws = this; }
    send() {}
    close() {}
  }
  vi.stubGlobal('WebSocket', Socket);
  vi.stubGlobal('fetch', vi.fn(async () => json(idle)));
  const { result } = renderHook(() => {
    const telemetry = useTelemetry();
    return { telemetry, timer: useFocusTimer(telemetry.connection) };
  });
  act(() => { ws.readyState = 1; ws.onopen(); });
  await waitFor(() => expect(result.current.timer.unsynced).toBe(false));
  act(() => ws.onmessage({ data: JSON.stringify({ type: 'focus_timer', ...running }) }));
  expect(result.current.timer.label).toBe('Before lunch');
  expect(result.current.telemetry.history).toHaveLength(0);
  act(() => ws.onclose());
  expect(result.current.timer.unsynced).toBe(true);
  expect(result.current.timer.running).toBe(true);
});

it('restores confirmed state offline, disables controls and refreshes once on reconnect', async () => {
  const fetch = vi.fn(async () => json(running));
  vi.stubGlobal('fetch', fetch);
  const first = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(first.result.current.label).toBe('Before lunch'));
  first.unmount();
  function Panel({ connection }) {
    return <FocusDetails resource={{}} focus={useFocusTimer(connection)} />;
  }
  const panel = render(<Panel connection="offline" />);
  expect(screen.getByText('Not synced')).toBeTruthy();
  expect(screen.getByText('Before lunch')).toBeTruthy();
  const pause = screen.getByRole('button', { name: 'Pause' });
  expect(pause.disabled).toBe(true);
  fireEvent.click(pause);
  expect(fetch).toHaveBeenCalledTimes(1);
  const tile = tileState({ steps: [{ action: { id: 'focus' } }] }, { focus: { unsynced: true, remaining: 60000 } });
  expect(tile.disabled).toBe(true);
  expect(tile.value).toContain('01:00');
  panel.rerender(<Panel connection="online" />);
  await waitFor(() => expect(pause.disabled).toBe(false));
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('retains a legacy session across failed upload, preserves timing, then clears it once', async () => {
  const saved = { minutes: 5, id: 'af94410a-dab9-4d4d-b507-c074f1012384',
    deadline: Date.now() + 90000, started: Date.now() - 240000, label: 'Before lunch' };
  localStorage.setItem(storageKey, JSON.stringify(saved));
  let migrations = 0;
  const fetch = vi.fn(async (url, init) => {
    if (url.pathname.endsWith('/migration')) {
      expect(JSON.parse(init.body)).toEqual({ session_id: saved.id, started_at: new Date(saved.started).toISOString(),
        deadline: new Date(saved.deadline).toISOString(), duration_s: 300, label: saved.label, revision: 0 });
      if (++migrations === 1) throw Error();
      return json({ ...running, remaining_s: 90, duration_s: 300 });
    }
    return json(idle);
  });
  vi.stubGlobal('fetch', fetch);
  const { result, rerender } = renderHook(connection => useFocusTimer(connection), { initialProps: 'online' });
  await waitFor(() => expect(migrations).toBe(1));
  expect(localStorage.getItem(storageKey)).toBeTruthy();
  act(() => result.current.retry());
  await waitFor(() => expect(result.current.unsynced).toBe(false));
  expect(result.current.minutes).toBe(5);
  expect(localStorage.getItem(storageKey)).toBeNull();
  rerender('offline');
  rerender('online');
  await waitFor(() => expect(result.current.unsynced).toBe(false));
  expect(migrations).toBe(2);
});

it('retains the legacy timer and displays the hub session when migration conflicts', async () => {
  const saved = { minutes: 15, deadline: Date.now() + 60000, id: 'e7847501-0cd5-46c9-b601-d877ccf051ab' };
  localStorage.setItem(storageKey, JSON.stringify(saved));
  const winner = { ...running, revision: 2, label: 'Hub session' };
  const fetch = vi.fn().mockResolvedValueOnce(json(running))
    .mockResolvedValueOnce(json({ detail: winner }, 409));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(result.current.label).toBe(winner.label));
  expect(fetch).toHaveBeenCalledTimes(2);
  const [url, options] = fetch.mock.calls[1];
  expect([url.pathname, options.method]).toEqual(['/api/focus/timer/migration', 'PUT']);
  expect(JSON.parse(options.body)).toMatchObject({ session_id: saved.id, revision: running.revision });
  expect(localStorage.getItem(storageKey)).toBe(JSON.stringify(saved));
  expect(result.current.minutes).toBe(30);
});
