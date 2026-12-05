import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { DeckPreview } from '../src/DeckPreview.jsx';
import DeckTouchStrip from '../src/DeckTouchStrip.jsx';
import { calendarGap, FocusDetails } from '../src/FocusControls.jsx';
import { timelineSegments } from '../src/AlertContext.jsx';
import { BillForecast } from '../src/ExpensesWidget.jsx';
import { BackupContents } from '../src/appearance.jsx';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import { logWindowError } from '../src/windowErrors.js';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale } from '../src/i18n/messages.js';

beforeEach(() => setLocale('en-US'));
afterEach(() => vi.useRealTimers());

it('fetches a read-only Deck plan and runs only after the explicit button is pressed', async () => {
  const run = vi.fn();
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ device: 'Studio', checked_at: null,
    steps: [{ action: 'webhook', name: 'HTTP Webhook', detail: 'example.test', delay_ms: 500, status: 'available' }] })));
  render(<DeckPreview selection={{ target: 'hub', revision: 2, scene: 'macros', slot: 1 }}
    onRun={run} canRun onClose={() => {}} />);
  await screen.findByText(/example.test/);
  expect(fetch.mock.calls[0][0].pathname).toBe('/api/deck/preview');
  expect(run).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Run' }));
  expect(run).toHaveBeenCalledOnce();
});

it('renders localized plugin names in the preview', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ device: 'Hub', steps: [
    { action: 'plugin', name: '插件', detail: { en: 'Start recording', zh: '开始录制' }, delay_ms: 0, status: 'available' }] })));
  render(<DeckPreview selection={{ target: 'hub', revision: 1, scene: 'studio', slot: 0 }} />);
  expect(await screen.findByText('Start recording', { exact: false })).toBeTruthy();
});

it('joins only same-metric samples inside the alert window and breaks at missing intervals', () => {
  const start = Date.UTC(2026, 11, 4, 12);
  const iso = (seconds) => new Date(start + seconds * 1000).toISOString();
  const data = { start: iso(0), end: iso(2400), device: 'hub', live_allowed: true, metric: 'disk_space', target: 'D:', unit: 'GiB', points: [] };
  const history = [-1, 10, 12, 17, 2500].map((s) => ({ timestamp: iso(s), sampling_interval_seconds: 2,
    disks: [{ mountpoint: 'D:', free_bytes: 2 ** 30 }, { mountpoint: 'C:', free_bytes: 0 }] }));
  expect(timelineSegments(data, history).map((g) => g.map((p) => p.value))).toEqual([[1, 1], [1]]);
  expect(timelineSegments({ ...data, device: 'mac' }, history)).toEqual([]);
});

it('uses the next timed calendar event, rounds down, caps duration and hides stale or running suggestions', () => {
  vi.useFakeTimers();
  const now = Date.parse('2026-12-04T18:00:00Z');
  vi.setSystemTime(now);
  const event = (minutes) => ({ source_id: 'work', title: 'Planning', start: new Date(now + minutes * 60000).toISOString() });
  const calendar = { timezone: 'America/Toronto', events: [{ ...event(5), all_day: true }, event(29)],
    sources: [{ id: 'work', updated_at: new Date(now).toISOString() }] };
  expect(calendarGap(calendar, now).minutes).toBe(20);
  for (const [minutes, expected] of [[9, undefined], [10, 5], [180, 120], [900, undefined]]) {
    expect(calendarGap({ ...calendar, events: [event(minutes)] }, now)?.minutes).toBe(expected);
  }
  expect(calendarGap({ ...calendar, sources: [{ id: 'work', updated_at: new Date(now - 1800001).toISOString() }] }, now)).toBeNull();
  const focus = { minutes: 30, remaining: 1800000, control: vi.fn() };
  const view = render(<FocusDetails calendar={calendar} focus={focus} resource={{}} />);
  fireEvent.click(screen.getByRole('button', { name: /Focus until the next event/ }));
  expect(focus.control).toHaveBeenCalledWith('start', 20, 'Before Planning');
  view.rerender(<FocusDetails calendar={calendar} focus={{ ...focus, running: true }} resource={{}} />);
  expect(screen.queryByRole('button', { name: /Focus until the next event/ })).toBeNull();
});

it('renders the original bill, estimate and rate date and hides the budget when unset', () => {
  const data = { base_currency: 'CAD', has_budget: false, total: '10.00', items: [
    { id: 1, name: 'Storage', date: '2026-12-09', currency: 'USD', amount: '8.00', estimate: '10.00', rate_date: '2026-12-04' }] };
  render(<BillForecast forecast={{ data }} />);
  expect(screen.getByText(/8.00 USD/)).toBeTruthy();
  expect(screen.getByText(/≈ 10.00 CAD.*2026-12-04/)).toBeTruthy();
  expect(screen.queryByText('Projected budget remaining at month end')).toBeNull();
});

it.each(['hub', 'desktop without a session', 'browser'])('sends from %s without manual pairing', async (client) => {
  const calls = [];
  if (client.startsWith('desktop')) {
    vi.stubGlobal('__TAURI__', { core: { invoke: async () => ({ mode: 'remote', device_id: 'mac' }) } });
  }
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname.endsWith('/recipients')) return Response.json([{ device_id: 'mac', name: 'Studio' }]);
    if (url.pathname.endsWith('/deliveries')) {
      calls.push([options.headers.get('X-Vitals-Device-Id'), JSON.parse(options.body)]);
      return Response.json({ id: 3 });
    }
    return Response.json([{ id: 1, kind: 'text', text: 'A note', created_at: '2026-12-04T12:00:00Z' }]);
  }));
  render(<I18nProvider><ScratchpadPage directHost={client === 'hub'} hub={{ device_id: 'hub', name: 'Hub' }}
    devices={[{ device_id: 'mac', name: 'Studio', os: 'macos' }]} /></I18nProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'Send to device…' }));
  expect(screen.queryByText('Verify a scratchpad device')).toBeNull();
  expect(screen.queryByText('Generate code')).toBeNull();
  expect(screen.queryByText('Enter the code generated for this Mac on the hub')).toBeNull();
  const dialog = within(screen.getByRole('dialog'));
  fireEvent.click(await dialog.findByRole('button', { name: 'Studio' }));
  expect(dialog.getByText('Send to Studio?')).toBeTruthy();
  expect(calls).toEqual([]);
  fireEvent.click(dialog.getByRole('button', { name: 'Send' }));
  await waitFor(() => expect(calls).toEqual([[client === 'hub' ? 'hub' : null, { target: 'mac' }]]));
});

it('shows partial and newer backup metadata with explicit unknown counts', () => {
  render(<BackupContents preview={{ counts: { scratchpad: 2, settings: 0 }, version: '99.0.0', newer: true,
    created_at: null, total_bytes: 1024, partial: true }} />);
  expect(screen.getByText('99.0.0')).toBeTruthy();
  expect(screen.getByRole('alert').textContent).toContain('newer');
  expect(screen.getByRole('status').textContent).toContain('could not be counted');
  expect(screen.getByText('1 KiB')).toBeTruthy();
});

it('ignores only the two benign ResizeObserver messages', () => {
  const log = vi.spyOn(console, 'error').mockImplementation(() => {});
  for (const message of ['ResizeObserver loop completed with undelivered notifications.', 'ResizeObserver loop limit exceeded']) logWindowError({ message });
  expect(log).not.toHaveBeenCalled();
  logWindowError({ message: 'another ResizeObserver failure' });
  expect(log).toHaveBeenCalledOnce();
});

it('temporarily disables only stale Mac audio, and releases on a new sample or after three seconds', () => {
  vi.useFakeTimers();
  const stale = new Date(Date.now() - 26000).toISOString();
  const strip = (at, key) => <DeckTouchStrip key={key} visible={false} deviceId="mac"
    target={{ device_id: 'mac', os: 'macos', snapshot: { volume_checked_at: at, volume: { percent: 30 } } }}
    faders={{ values: { percent: 30 } }} />;
  const view = render(strip(stale, 1));
  expect(screen.getAllByRole('slider')[0].disabled).toBe(true);
  view.rerender(strip(new Date().toISOString(), 1));
  expect(screen.getAllByRole('slider')[0].disabled).toBe(false);
  view.rerender(strip(stale, 2));
  act(() => vi.advanceTimersByTime(3000));
  expect(screen.getAllByRole('slider')[0].disabled).toBe(false);
});

it('warns about omitted history before restoring a legacy backup', () => {
  const preview = { counts: {}, total_bytes: 1024, legacy_format: true };
  const view = render(<BackupContents preview={preview} />);
  expect(screen.getByRole('alert').textContent).toMatch(/upgrade it in place and export a new backup/i);
  view.rerender(<BackupContents preview={{ ...preview, legacy_format: false }} />);
  expect(screen.queryByRole('alert')).toBeNull();
});
