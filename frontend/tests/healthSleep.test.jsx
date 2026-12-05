import { fireEvent, render, screen, within } from '@testing-library/react';
import { beforeAll, expect, it, vi } from 'vitest';
import TodayPage from '../src/TodayPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';

vi.mock('../src/HealthTrend.jsx', () => ({ default: () => null }));

beforeAll(async () => {
  await import('../src/HealthDetails.jsx');
});

const cachedSleep = { total_minutes: 555, stages: { deep: 55 }, start: '2026-11-24T01:00:00Z', end: '2026-11-24T10:15:00Z' };

function renderHealth(sleep, detailedSleep = cachedSleep) {
  const metrics = { steps: { recent_days: 0 }, sleep_minutes: { recent_days: 0 }, resting_heart_rate: { recent_days: 0 } };
  vi.stubGlobal('fetch', vi.fn(async (url) => Response.json(url.pathname === '/api/health/summary' ? {
    sleep: cachedSleep, available: true, date: '2026-11-25', updated_at: '2026-11-25T21:44:00Z', timezone: 'America/New_York', ...sleep,
  } : url.pathname === '/api/health/detail/sleep' ? { sleep: detailedSleep, weekly: [], hourly: [], timezone: 'America/New_York' } : { metrics })));
  render(<I18nProvider><TodayPage widgets={{ host: false, media: false, weather: false, calendar: false, tasks: false,
    countdowns: false, rates: false, 'ai-usage': false, expenses: false, peripherals: false }}
    cardOrder={['health']} cardWidths={{ health: 'wide' }} media={{}} hub={{}} /></I18nProvider>);
}

function openHealth() {
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: t('健康') }) }));
  return within(screen.getByRole('dialog', { name: t('健康') }));
}

async function openSleep(health) {
  fireEvent.click(health.getByRole('button', { name: t('查看{p1}详情', { p1: t('睡眠') }) }));
  const sleep = within(await screen.findByRole('dialog', { name: t('睡眠详情') }));
  await sleep.findByText(t('今日每小时睡眠时长'));
  return sleep;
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
  const dialog = openHealth();
  expect(dialog.getAllByText(message)).toHaveLength(2);
  expect(dialog.queryByRole('alert')).toBeNull();
  const sleep = await openSleep(dialog);
  expect(sleep.getByRole('status').textContent).toBe(message);
  expect(sleep.queryByText(t('实际睡眠'))).toBeNull();
  expect(sleep.queryByText(t('入睡'))).toBeNull();
  expect(sleep.queryByText(t('睡眠阶段'))).toBeNull();
});

it.each([60, 420])('shows overnight minutes without stages or times from a %s-minute daytime session', async (total_minutes) => {
  const nap = { total_minutes, stages: { deep: 55 }, start: '2026-11-25T17:00:00Z', end: '2026-11-25T18:00:00Z' };
  renderHealth({ sleep: nap, sleep_status: 'recorded', sleep_minutes: 420 }, nap);
  expect(await screen.findByText(t('{p1} 小时 {p2} 分', { p1: 7, p2: 0 }))).toBeTruthy();
  expect(screen.queryByText(t('{p1}分', { p1: 55 }))).toBeNull();
  const sleep = await openSleep(openHealth());
  expect(sleep.getByText(t('{p1} 小时 {p2} 分', { p1: 7, p2: 0 }))).toBeTruthy();
  expect(sleep.getByText(t('暂无分期数据'))).toBeTruthy();
  expect(sleep.queryByText(t('入睡'))).toBeNull();
});

it('uses the hub-selected after-midnight sleep in both views', async () => {
  const sleep = { total_minutes: 420, stages: { deep: 75 }, start: '2026-11-25T06:00:00Z', end: '2026-11-25T13:00:00Z' };
  renderHealth({ sleep, sleep_status: 'recorded', sleep_minutes: 420, sleep_is_last_night: true });
  expect(await screen.findByText(t('{p1}分', { p1: 75 }))).toBeTruthy();
  const detail = await openSleep(openHealth());
  expect(detail.getByText(/01:00/)).toBeTruthy();
});

it('keeps the overnight session’s minutes, stages and times when detail returns a different session', async () => {
  const overnight = { total_minutes: 420, stages: { deep: 90 }, start: '2026-11-25T03:00:00Z', end: '2026-11-25T10:00:00Z' };
  renderHealth({ sleep: overnight, sleep_status: 'recorded', sleep_minutes: overnight.total_minutes });
  expect(await screen.findByText(t('{p1}分', { p1: 90 }))).toBeTruthy();
  const sleep = await openSleep(openHealth());
  expect(sleep.getByText(t('入睡'))).toBeTruthy();
  expect(sleep.getByText(/22:00/)).toBeTruthy();
  expect(sleep.getByText(t('{p1} 小时 {p2} 分', { p1: 1, p2: 30 }))).toBeTruthy();
  expect(sleep.queryByText(t('{p1} 分', { p1: 55 }))).toBeNull();
});
