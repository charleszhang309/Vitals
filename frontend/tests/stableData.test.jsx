import { act, render, renderHook, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { timelineSegments } from '../src/AlertContext.jsx';
import { ExpensesDetails } from '../src/ExpensesWidget.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { useFocusTimer } from '../src/useFocusTimer.js';

it('restores a custom idle duration without changing the confirmed hub timer', async () => {
  localStorage.clear();
  const idle = { state: 'idle', duration_s: 900, remaining_s: 900, revision: 5 };
  const fetch = vi.fn(async () => Response.json(idle));
  vi.stubGlobal('fetch', fetch);
  const first = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(first.result.current.available).toBe(true));
  await act(async () => first.result.current.reset(38));
  first.unmount();
  const second = renderHook(() => useFocusTimer('online'));
  await waitFor(() => expect(second.result.current.available).toBe(true));
  expect(second.result.current.minutes).toBe(38);
  expect(fetch.mock.calls).toHaveLength(2);
});

it('uses exact mountpoints and skips hub history for restored alerts', () => {
  const stamp = '2026-12-04T12:00:00Z';
  const disk = '/Volumes/Work, Archive';
  const data = { start: stamp, end: stamp, device: 'hub', live_allowed: true, target: disk, targets: [disk],
    metric: 'disk_space', unit: 'GiB', points: [] };
  const history = [{ timestamp: stamp, disks: [{ mountpoint: disk, free_bytes: 2 ** 30 }] }];
  expect(timelineSegments(data, history)[0][0].value).toBe(1);
  expect(timelineSegments({ ...data, live_allowed: false }, history)).toEqual([]);
});

it('invalidates the open forecast on a revision change outside the two preview rows', async () => {
  let forecasts = 0;
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (url.pathname !== '/api/expenses/forecast') return Response.json({ items: [] });
    forecasts++;
    return Response.json({ base_currency: 'CAD', items: [], missing_rates: [], total: '0' });
  }));
  const summary = { base_currency: 'CAD', monthly_count: 0, missing_rates: [], month_total: '0',
    totals_by_currency: {}, upcoming_bills: [], forecast_revision: 'first' };
  const panel = data => <I18nProvider><ExpensesDetails resource={{ data, retry: vi.fn() }} /></I18nProvider>;
  const view = render(panel(summary));
  await waitFor(() => expect(forecasts).toBe(1));
  await act(async () => view.rerender(panel({ ...summary })));
  expect(forecasts).toBe(1);
  view.rerender(panel({ ...summary, forecast_revision: 'second' }));
  await waitFor(() => expect(forecasts).toBe(2));
});
