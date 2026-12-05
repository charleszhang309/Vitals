import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { requestTimeout } from '../src/api.js';
import AlertContext from '../src/AlertContext.jsx';
import TodayPage from '../src/TodayPage.jsx';
import { ExpensesDetails } from '../src/ExpensesWidget.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';
import english from '../src/i18n/en-US.js';
import deck from '../src/i18n/deck-en-US.js';
import plugins from '../src/i18n/plugin-en-US.js';
import { overviewModules } from '../src/overviewCards.js';
import useOverviewResource from '../src/useOverviewResource.js';

it('budgets time for every file in a multipart upload and for binary backups', () => {
  const blob = new Blob(['sample']);
  Object.defineProperty(blob, 'size', { value: 512 * 1024 ** 2 });
  const file = new File(['sample'], 'backup.zip');
  Object.defineProperty(file, 'size', { value: blob.size });
  const form = new FormData();
  form.append('file', file);
  form.append('second', file);
  expect(requestTimeout(blob)).toBeGreaterThan(210000);
  expect(requestTimeout(form)).toBeGreaterThan(requestTimeout(blob));
  expect(requestTimeout('{}')).toBe(30000);
});

it('keeps the overview resource stable across unrelated renders', () => {
  const { result, rerender } = renderHook(() => useOverviewResource('/api/calendar/events', null, false));
  const first = result.current;
  rerender();
  expect(result.current).toBe(first);
  act(() => result.current.setData({ events: [] }));
  expect(result.current).not.toBe(first);
});

it('has no conflicting translations between the UI, Deck and plugin catalogs', () => {
  const seen = new Map();
  for (const catalog of [english, deck, plugins]) {
    for (const [key, value] of Object.entries(catalog)) {
      if (seen.has(key)) expect(value, key).toBe(seen.get(key));
      seen.set(key, value);
    }
  }
  expect([english['下载'], english['下载文件夹'], english['标准 1×1'], english['标准键 1×1']])
    .toEqual(['Download', 'Downloads', 'Standard 1×1', '1×1']);
});

it('uses the selected peripheral target in the card and detail without a device snapshot', async () => {
  const fetch = vi.fn(async () => Response.json({ devices: [] }));
  vi.stubGlobal('fetch', fetch);
  const widgets = Object.fromEntries(overviewModules.map(({ id }) => [id, id === 'peripherals']));
  render(<I18nProvider><TodayPage widgets={widgets} cardOrder={['peripherals']} cardWidths={{}}
    media={{}} hub={{ device_id: 'hub' }} peripheralDeviceId="remote" /></I18nProvider>);
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: t('外设电量') }) }));
  await waitFor(() => expect(fetch.mock.calls.map(([url]) => url.search)).toEqual(['?target=remote', '?target=remote']));
});

it('exposes alert values, units and gap times through a native disclosure', async () => {
  const start = '2026-12-04T12:00:00Z', end = '2026-12-04T12:02:00Z';
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ start, end, alert_at: end, device: 'mac', unit: '°C',
    points: [{ at: start, segment: 1, value: 75 }, { at: end, segment: 2, value: 89 }] })));
  render(<AlertContext item={{ id: 1, title: 'CPU' }} history={[]} />);
  const details = (await screen.findByText(t('采样记录'))).closest('details');
  fireEvent.click(details.querySelector('summary'));
  const table = within(await screen.findByRole('table', { name: t('采样记录') }));
  for (const reading of ['75 °C', '89 °C', t('部分时段无数据')]) expect(table.getByRole('cell', { name: reading })).toBeTruthy();
  expect(table.getByText(/ – /)).toBeTruthy();
});

it('retains the subscription draft on a field conflict and refreshes the source for reopening', async () => {
  const row = { id: 9, amount: '20.00', currency: 'CAD', name: 'Plan', cycle: 'month', next_billing_date: '2026-12-10', active: true };
  let conflict = false;
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    if (init.method === 'PATCH') {
      expect(JSON.parse(init.body)).toEqual({ name: 'My plan', expected: { name: 'Plan' } });
      conflict = true;
      return Response.json({ detail: 'Changed elsewhere' }, { status: 409 });
    }
    return Response.json({ base_currency: 'CAD', items: url.pathname === '/api/subscriptions'
      ? [{ ...row, name: conflict ? 'New name' : row.name }] : [] });
  }));
  const data = { base_currency: 'CAD', monthly_count: 0, month_total: '0', missing_rates: [] };
  render(<I18nProvider><ExpensesDetails resource={{ data, retry: vi.fn() }} /></I18nProvider>);
  fireEvent.click(screen.getByRole('tab', { name: t('订阅') }));
  fireEvent.click(await screen.findByRole('button', { name: t('编辑{p1}', { p1: 'Plan' }) }));
  fireEvent.change(screen.getByLabelText(t('订阅名称')), { target: { value: 'My plan' } });
  fireEvent.click(screen.getByRole('button', { name: t('保存订阅') }));
  expect(await screen.findByText('Changed elsewhere')).toBeTruthy();
  expect(screen.getByLabelText(t('订阅名称')).value).toBe('My plan');
  fireEvent.click(screen.getByRole('button', { name: t('取消') }));
  expect(await screen.findByRole('button', { name: t('编辑{p1}', { p1: 'New name' }) })).toBeTruthy();
});

it('sends only edited receipt fields and removes the budget for the displayed currency', async () => {
  const item = { id: 7, amount: '100.00', merchant: 'Cafe', currency: 'CAD', note: 'old', category: '', card: '',
    occurred_at: '2026-12-04T12:00:05Z' };
  const writes = [];
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    if (init.body) writes.push([url.pathname, JSON.parse(init.body)]);
    return Response.json({ items: url.pathname === '/api/expenses' ? [item] : [], base_currency: 'CAD' });
  }));
  const data = { base_currency: 'CAD', monthly_count: 1, month_total: '100', missing_rates: [],
    monthly_budget: { amount: '200', used_percent: 50, remaining: '100' } };
  render(<I18nProvider><ExpensesDetails resource={{ data, retry: vi.fn() }} /></I18nProvider>);
  fireEvent.click(await screen.findByRole('button', { name: t('编辑{p1}', { p1: 'Cafe' }) }));
  fireEvent.change(screen.getByLabelText(t('备注')), { target: { value: 'new' } });
  fireEvent.click(screen.getByRole('button', { name: t('保存账单') }));
  await waitFor(() => expect(writes[0]).toEqual(['/api/expenses/7', { note: 'new', expected: { note: 'old' } }]));
  fireEvent.click(screen.getByRole('button', { name: t('编辑预算') }));
  fireEvent.click(screen.getByRole('button', { name: t('移除预算') }));
  await waitFor(() => expect(writes[1]).toEqual(['/api/expenses/budget', { amount: null, currency: 'CAD' }]));
});

it.each([
  ['expenses', 'amount'], ['subscriptions', 'amount'],
  ['expenses', 'currency'], ['subscriptions', 'currency'],
])('guards the opening amount and currency when editing %s %s', async (list, field) => {
  const subscription = list === 'subscriptions';
  const row = { id: 7, amount: '100.00', currency: 'CAD', ...(subscription
    ? { name: 'Plan', cycle: 'month', next_billing_date: '2026-12-10', active: true }
    : { merchant: 'Cafe', note: '', category: '', card: '', occurred_at: '2026-12-04T12:00:00Z' }) };
  let patch;
  vi.stubGlobal('fetch', vi.fn(async (url, init) => {
    if (init.method === 'PATCH') {
      patch = { path: url.pathname, body: JSON.parse(init.body) };
      return Response.json({ detail: 'Changed elsewhere' }, { status: 409 });
    }
    return Response.json({ base_currency: 'CAD', items: url.pathname === '/api/' + list ? [row] : [] });
  }));
  const data = { base_currency: 'CAD', monthly_count: 1, month_total: '100', missing_rates: [] };
  render(<I18nProvider><ExpensesDetails resource={{ data, retry: vi.fn() }} /></I18nProvider>);
  if (subscription) fireEvent.click(screen.getByRole('tab', { name: t('订阅') }));
  fireEvent.click(await screen.findByRole('button', { name: t('编辑{p1}', { p1: subscription ? 'Plan' : 'Cafe' }) }));
  const input = screen.getByLabelText(t(field === 'amount' ? '金额' : '币种'));
  const value = field === 'amount' ? '10.00' : 'USD';
  fireEvent.change(input, { target: { value } });
  fireEvent.click(screen.getByRole('button', { name: t(subscription ? '保存订阅' : '保存账单') }));
  expect(await screen.findByText('Changed elsewhere')).toBeTruthy();
  expect(patch).toEqual({ path: '/api/' + list + '/7', body: { [field]: value, expected: { amount: '100.00', currency: 'CAD' } } });
  expect(input.value).toBe(value);
});
