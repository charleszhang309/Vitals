import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import TodayPage from '../src/TodayPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';

vi.mock('../src/HealthTrend.jsx', () => ({ default: () => null }));

const cachedSleep = { total_minutes: 555, stages: { deep: 55 } };

function renderHealth(sleep) {
  const metrics = { steps: { recent_days: 0 }, sleep_minutes: { recent_days: 0 }, resting_heart_rate: { recent_days: 0 } };
  vi.stubGlobal('fetch', vi.fn(async (url) => Response.json(url.pathname === '/api/health/summary' ? {
    sleep: cachedSleep, available: true, updated_at: '2026-11-25T21:44:00Z', timezone: 'America/New_York', ...sleep,
  } : { metrics })));
  render(<I18nProvider><TodayPage widgets={{ host: false, media: false, weather: false, calendar: false, tasks: false,
    countdowns: false, rates: false, 'ai-usage': false, expenses: false, peripherals: false }}
    cardOrder={['health']} cardWidths={{ health: 'wide' }} media={{}} hub={{}} /></I18nProvider>);
}

it.each([
  [{ sleep_status: 'pending_sync', last_health_sync: '2026-11-25T21:44:00Z' }, '尚未同步 · 最近同步 {p1}', { p1: '16:44' }],
  [{ sleep_status: 'pending_sync', last_health_sync: null, no_data_today: true }, '今天还没有收到健康数据'],
  [{ sleep_status: 'not_recorded', last_health_sync: null }, '未记录'],
])('shows the sleep status on the preview and detail without showing cached sleep', async (summary, key, params) => {
  renderHealth({ ...summary, sleep_minutes: null });
  const message = t(key, params);
  const preview = await screen.findAllByText(message);
  expect(preview.every((node) => node.classList.contains('widget-muted'))).toBe(true);
  expect(screen.queryByText(t('{p1} 小时 {p2} 分', { p1: 9, p2: 15 }))).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: t('健康') }) }));
  const dialog = within(screen.getByRole('dialog', { name: t('健康') }));
  expect(dialog.getAllByText(message)).toHaveLength(2);
  expect(dialog.queryByRole('alert')).toBeNull();
});

it('uses the last-night total even when the latest sleep record has a different duration', async () => {
  renderHealth({ sleep_status: 'recorded', sleep_minutes: 420 });
  expect(await screen.findByText(t('{p1} 小时 {p2} 分', { p1: 7, p2: 0 }))).toBeTruthy();
  expect(screen.queryByText(t('{p1} 小时 {p2} 分', { p1: 9, p2: 15 }))).toBeNull();
});
