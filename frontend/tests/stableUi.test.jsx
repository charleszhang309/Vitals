import { readFileSync } from 'node:fs';
import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import postcss from 'postcss';
import { expect, it, vi } from 'vitest';
import { timelineSegments } from '../src/AlertContext.jsx';
import { ExpensesDetails } from '../src/ExpensesWidget.jsx';
import { NetworkSettings } from '../src/HostConfigSettings.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale, t } from '../src/i18n/messages.js';
import useOverviewResource from '../src/useOverviewResource.js';

it('discards a pending system info response immediately when access is invalidated', async () => {
  let finish;
  const fetch = vi.fn(() => new Promise(resolve => { finish = resolve; }));
  vi.stubGlobal('fetch', fetch);
  const { result } = renderHook(() => useOverviewResource('/api/system/info', null));
  const stale = finish;
  await act(async () => {
    result.current.replace(null);
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
    stale(Response.json({ host_session: true }));
  });
  expect(result.current.data).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => finish(Response.json({ host_session: false })));
  expect(result.current.data.host_session).toBe(false);
});

it.each([375, 768, 1280])('keeps both listen presets on one line in both languages at %ipx', width => {
  // jsdom has no layout engine. Apply the matching feature rules to the real controls.
  const style = document.createElement('style');
  postcss.parse(readFileSync('src/views.css', 'utf8')).walkRules(rule => {
    if (!rule.selector.startsWith('.host-listen-scope')) return;
    if (rule.parent.type === 'atrule') {
      const [, bound, limit] = rule.parent.params.match(/^\((min|max)-width: (\d+)px\)$/);
      if (bound === 'min' ? width < Number(limit) : width > Number(limit)) return;
    }
    style.textContent += rule.toString();
  });
  document.head.append(style);
  try {
    for (const locale of ['en-US', 'zh-CN']) {
      setLocale(locale);
      const view = render(<NetworkSettings config={{ host: '::', port: 3993, effective_port: 3993 }} />);
      const group = screen.getByRole('group', { name: t('监听范围') });
      expect(getComputedStyle(group).flexWrap).toBe('nowrap');
      for (const key of ['本机与 Tailscale（推荐）', '仅限本机']) {
        const button = within(group).getByRole('button', { name: t(key) });
        expect(getComputedStyle(button).whiteSpace).toBe('nowrap');
        if (width === 375) expect(getComputedStyle(button).paddingInline).toBe('8px');
      }
      view.unmount();
    }
  } finally { style.remove(); }
});

it('keeps restored and unverified hub history separate and matches complete mountpoint names', () => {
  const start = '2026-12-04T10:00:00Z', end = '2026-12-04T10:02:00Z';
  const targets = ['/Volumes/Work, Archive', '/Volumes/Backup'];
  const data = { start, end, target: targets.join(', '), targets, device: 'hub', metric: 'disk_space', unit: 'GiB',
    points: [{ at: start, value: 12, interval: 60 }] };
  const history = [{ timestamp: end, sampling_interval_seconds: 60, disks: [
    { mountpoint: 'Archive', free_bytes: 0 }, { mountpoint: targets[0], free_bytes: 2 ** 30 },
    { mountpoint: targets[1], free_bytes: 4 * 2 ** 30 }] }];
  const values = context => timelineSegments(context, history).flat().map(p => p.value);
  expect(values(data)).toEqual([12]);
  expect(values({ ...data, live_allowed: false })).toEqual([12]);
  expect(values({ ...data, live_allowed: true })).toEqual([12, 1]);
});

it('skips subscription serialization and returns to page one on a forecast revision change', async () => {
  setLocale('en-US');
  const pages = [];
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (url.pathname !== '/api/expenses/forecast') return Response.json({ items: [] });
    const page = url.searchParams.get('after_id');
    pages.push(page);
    return Response.json({ items: [], base_currency: 'CAD', total: '0', next_cursor: page ? null : { after_date: '2026-12-04', after_id: 2 } });
  }));
  const data = { base_currency: 'CAD', missing_rates: [], monthly_count: 0, month_total: '0', forecast_revision: 'one',
    get upcoming_bills() { throw new Error('The forecast revision covers subscription changes'); } };
  const ledger = revision => <I18nProvider><ExpensesDetails resource={{
    data: Object.assign(Object.create(data), { forecast_revision: revision }), retry: vi.fn(),
  }} /></I18nProvider>;
  const view = render(ledger('one'));
  fireEvent.click(await screen.findByRole('button', { name: t('下一页') }));
  await waitFor(() => expect(pages).toEqual([null, '2']));
  await act(async () => view.rerender(ledger('one')));
  expect(pages).toEqual([null, '2']);
  view.rerender(ledger('two'));
  await waitFor(() => expect(pages).toEqual([null, '2', null]));
});
