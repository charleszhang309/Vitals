import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog, OverviewSettings } from '../src/appearance.jsx';
import { formatAiTaskAge, formatAiTaskElapsed, groupAiTasks, receiveAiTasks, refreshAiTasksOnReconnect } from '../src/aiTasks.js';
import { I18nProvider } from '../src/i18n/index.jsx';
import english from '../src/i18n/en-US.js';
import { setLocale, t } from '../src/i18n/messages.js';
import { defaultCardOrder, overviewModules, readOverviewWidgets } from '../src/overviewCards.js';
import TodayPage from '../src/TodayPage.jsx';
import { useTelemetry } from '../src/useTelemetry.js';

const monitorPath = '/api/ai-tasks';
const setupPath = '/api/setup/config';
const retention = 12;
const start = Date.parse('2026-12-14T15:00:00Z');
const off = { enabled: false, retention_hours: retention, tasks: [], devices: [], updated_at: start };
const host = { device_id: 'host', device_name: 'PC', online: true, collecting: true,
  hooks: { desired: false, installed: false, error: null } };
const agent = { device_id: 'mac', device_name: 'MacBook', online: false, collecting: false,
  hooks: { desired: true, installed: null, error: 'Invalid Claude Code settings' } };
const hub = { device_id: 'hub', name: 'PC', platform: 'windows', online: true };

function task(title, state, updates = {}) {
  return { id: `codex:host:${title}`, tool: 'codex', device_id: 'host', device_name: 'PC', project: 'vitals', title,
    state, detail: null, confidence: 'confirmed', client: 'desktop', turn_started_at: start,
    last_activity_at: start + 10_000, ended_at: state === 'completed' || state === 'error' ? start + 60_000 : null,
    ...updates };
}

function snapshot(tasks = [], devices = [host, agent]) {
  return { ...off, enabled: true, tasks, devices, updated_at: start + 60_000 };
}

const hidden = Object.fromEntries(overviewModules.map(({ id }) => [id, false]));
function Overview({ widgets = { ...hidden, 'ai-tasks': true }, deviceId = 'hub' }) {
  return <TodayPage widgets={widgets} cardOrder={['ai-tasks']} cardWidths={{}} media={{}} hub={hub} peripheralDeviceId={deviceId} />;
}

function renderEnglish(element) {
  return render(<I18nProvider>{element}</I18nProvider>);
}

beforeEach(() => {
  setLocale('en-US');
  localStorage.setItem('vitals.language', 'en-US');
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/'));
});

it('starts hidden for new and upgrading users, enables from Edit layout, and shares one initial GET', async () => {
  expect(readOverviewWidgets(null)['ai-tasks']).toBe(false);
  expect(readOverviewWidgets({ widgets: { weather: false } })['ai-tasks']).toBe(false);
  expect(readOverviewWidgets({ widgets: { 'ai-tasks': true } })['ai-tasks']).toBe(true);
  const fetch = vi.fn(async () => Response.json(off));
  vi.stubGlobal('fetch', fetch);
  function Layout() {
    const [widgets, setWidgets] = useState(hidden);
    return <>
      <OverviewSettings appearance={{ preferences: { widgets, cardOrder: defaultCardOrder, cardWidths: {} },
        update: (_, next) => setWidgets(next) }} />
      <Overview widgets={widgets} />
    </>;
  }
  renderEnglish(<Layout />);
  const toggle = screen.getByRole('switch', { name: t('显示{p1}', { p1: 'AI Tasks' }) });
  const open = () => screen.queryByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) });
  expect(toggle.checked).toBe(false);
  expect(open()).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(toggle);
  expect(open()).toBeTruthy();
  expect(await screen.findByText(/Enable it under Settings/)).toBeTruthy();
  fireEvent.click(toggle);
  expect(open()).toBeNull();
  fireEvent.click(toggle);
  expect(screen.getByText(/Enable it under Settings/)).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).toEqual([monitorPath]);
});

it('applies enable, tasks and disable frames from the metrics socket without polling', () => {
  let socket;
  class FakeSocket {
    static CLOSING = 2;
    readyState = 1;
    constructor() { socket = this; }
    close() { this.readyState = 3; }
  }
  vi.stubGlobal('WebSocket', FakeSocket);
  const fetch = vi.fn(async () => Response.json(off));
  vi.stubGlobal('fetch', fetch);
  receiveAiTasks(off);
  function LiveOverview() {
    useTelemetry();
    return <Overview />;
  }
  renderEnglish(<LiveOverview />);
  const transfer = (data) => act(() => socket.onmessage({ data: JSON.stringify({ type: 'ai_tasks', ...data }) }));
  transfer(snapshot());
  expect(screen.getByText('No recent AI tasks')).toBeTruthy();
  transfer(snapshot([task('Run diagnostics', 'running')]));
  expect(screen.getByText('Run diagnostics')).toBeTruthy();
  expect(screen.getByText('Needs you 0 · Running 1')).toBeTruthy();
  transfer(off);
  expect(screen.queryByText('Run diagnostics')).toBeNull();
  expect(screen.getByText(/Enable it under Settings/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
});

it('shares one refresh per reconnect with an open detail and ignores refreshes without an Overview reader', async () => {
  const fetch = vi.fn(async () => Response.json(off));
  vi.stubGlobal('fetch', fetch);
  receiveAiTasks(snapshot([task('Missed disable', 'running')]));
  const { unmount } = renderEnglish(<Overview />);
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
  const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
  expect(detail.getByText('Missed disable')).toBeTruthy();
  act(() => refreshAiTasksOnReconnect());
  expect(await detail.findByText(/Enable it under Settings/)).toBeTruthy();
  expect(detail.queryByText('Missed disable')).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).toEqual([monitorPath]);
  unmount();
  act(() => refreshAiTasksOnReconnect());
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('keeps the cached snapshot after a failed refresh and favors live frames over older responses', async () => {
  let respond;
  const fetch = vi.fn().mockRejectedValueOnce(new Error('offline')).mockImplementationOnce(() =>
    new Promise((resolve) => { respond = resolve; }));
  vi.stubGlobal('fetch', fetch);
  receiveAiTasks(snapshot([task('Cached task', 'running')]));
  renderEnglish(<Overview />);
  await act(async () => refreshAiTasksOnReconnect());
  expect(screen.getByText('Cached task')).toBeTruthy();
  act(() => refreshAiTasksOnReconnect());
  await act(async () => {
    receiveAiTasks(snapshot([task('Live task', 'running')]));
    respond(Response.json(off));
  });
  expect(screen.getByText('Live task')).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
});

it('groups by priority and newest activity, caps the preview and highlights attention', () => {
  const quiet = task('Quiet work', 'running', { detail: 'quiet', confidence: 'inferred', last_activity_at: start + 40_000 });
  const question = task('Older question', 'needs_user', { detail: 'question', confidence: 'inferred' });
  const approval = task(null, 'needs_user', { project: 'Runner', detail: 'approval', last_activity_at: start + 30_000 });
  const completed = task('Completed work', 'completed');
  const stale = task('Stale work', 'error', { detail: 'stale', confidence: 'inferred' });
  const tasks = [completed, stale, quiet, question, approval];
  expect(Object.values(groupAiTasks(tasks)).flat()).toEqual([approval, question, quiet, stale, completed]);
  receiveAiTasks(snapshot([...tasks, task('Remote task', 'running', { device_id: 'mac' })]));
  const { container } = renderEnglish(<Overview />);
  const widget = container.querySelector('[data-widget="ai-tasks"]');
  expect(within(widget).getByText('Needs you 2 · Running 2')).toBeTruthy();
  expect(widget.dataset.needsUser).toBe('true');
  const rows = within(widget).getAllByRole('listitem');
  expect(rows.map(row => row.dataset.state)).toEqual(['needs_user', 'needs_user', 'running']);
  expect(within(rows[0]).getByText('Runner')).toBeTruthy();
  expect(within(rows[0]).getByText('Waiting for approval').dataset.state).toBe('needs_user');
  expect(within(rows[1]).getByText('Older question')).toBeTruthy();
  expect(within(rows[2]).getByText('May be waiting').dataset.inferred).toBe('true');
});

it('filters grouped details by tool and device, labels inference and restores modal focus', async () => {
  receiveAiTasks(snapshot([
    task('Waiting Codex', 'running', { detail: 'quiet', confidence: 'inferred' }),
    task('Stale Codex', 'error', { detail: 'stale', confidence: 'inferred' }),
    task('Mac approval', 'needs_user', { id: 'claude_code:mac:approval', tool: 'claude_code', device_id: 'mac',
      device_name: 'MacBook', detail: 'approval', client: 'cli' }),
  ]));
  renderEnglish(<Overview />);
  const opener = screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) });
  opener.focus();
  fireEvent.click(opener);
  const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
  expect(document.activeElement).toBe(detail.getByRole('heading', { name: 'AI Tasks' }).closest('.modal-body'));
  const devices = detail.getByRole('combobox', { name: 'Device' });
  expect(devices.selectedOptions[0].text).toBe('All devices');
  expect(detail.getByRole('heading', { name: 'Running · 1' })).toBeTruthy();
  expect(detail.getByRole('heading', { name: 'Error · 1' })).toBeTruthy();
  expect(detail.getByText('May have been interrupted')).toBeTruthy();
  expect(detail.getAllByTitle(/Codex does not log approval waits/)).toHaveLength(2);
  expect(detail.getAllByText('Desktop', { exact: true })).toHaveLength(2);
  expect(detail.getAllByText(/Last activity/)).toHaveLength(3);
  expect(detail.getByText('Mac approval')).toBeTruthy();
  fireEvent.change(devices, { target: { value: 'host' } });
  fireEvent.click(detail.getByRole('button', { name: 'Claude Code' }));
  expect(detail.getByText('No AI tasks match these filters')).toBeTruthy();
  fireEvent.change(devices, { target: { value: 'mac' } });
  expect(detail.getByRole('heading', { name: 'Needs you · 1' })).toBeTruthy();
  expect(detail.getByText('Waiting for approval')).toBeTruthy();
  expect(detail.getByText('Device offline')).toBeTruthy();
  fireEvent.change(devices, { target: { value: '' } });
  fireEvent.click(detail.getByRole('button', { name: 'All' }));
  expect(detail.getByText('Waiting Codex')).toBeTruthy();
  expect(detail.getByText('Mac approval')).toBeTruthy();
  fireEvent.keyDown(document, { key: 'Escape' });
  await waitFor(() => expect(document.activeElement).toBe(opener));
});

it('shows an offline Mac task that needs attention while Overview is on the host', () => {
  const ended = Date.now() - 7_210_000;
  receiveAiTasks(snapshot([task('Last known task', 'completed', {
    device_id: 'mac', device_name: 'MacBook', ended_at: ended, last_activity_at: ended,
  }), task('Mac question', 'needs_user', { device_id: 'mac', device_name: 'MacBook', detail: 'question' }),
  task('Host work', 'running')]));
  renderEnglish(<Overview />);
  expect(screen.getByText('Needs you 1 · Running 1')).toBeTruthy();
  const [question, running] = screen.getAllByRole('listitem');
  expect(within(question).getByText('Mac question')).toBeTruthy();
  expect(within(question).getByText(/^MacBook · Codex/)).toBeTruthy();
  expect(within(question).getByText('Device offline')).toBeTruthy();
  expect(within(running).queryByText('Device offline')).toBeNull();
  expect(screen.getByText('Completed · 2 hr ago')).toBeTruthy();
});

it('formats elapsed and completion age and stops the elapsed clock offscreen or in a hidden tab', () => {
  const running = task('Timed task', 'running');
  const completed = task('Closed task', 'completed');
  expect(formatAiTaskElapsed(running, start + 3_780_000)).toBe('1 hr 3 min');
  expect(formatAiTaskElapsed(completed, start + 3_780_000)).toBe('1 min');
  expect(formatAiTaskElapsed({ ...running, turn_started_at: null }, start)).toBe('');
  setLocale('zh-CN');
  expect(formatAiTaskAge(start, start + 7_200_000)).toBe('2 小时前');
  setLocale('en-US');
  vi.useFakeTimers();
  vi.setSystemTime(start);
  const observers = [];
  vi.stubGlobal('IntersectionObserver', class {
    constructor(callback) { observers.push({ observer: this, callback }); }
    observe(target) { this.target = target; }
    disconnect() {}
  });
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  receiveAiTasks(snapshot([running]));
  const { unmount } = renderEnglish(<Overview />);
  try {
    const { callback } = observers.find(({ observer }) => observer.target?.dataset.widget === 'ai-tasks');
    const advance = (ms) => act(() => vi.advanceTimersByTime(ms));
    act(() => callback([{ isIntersecting: true }]));
    advance(29_999);
    expect(screen.getByText(/0 sec$/)).toBeTruthy();
    advance(1);
    expect(screen.getByText(/30 sec$/)).toBeTruthy();
    act(() => callback([{ isIntersecting: false }]));
    advance(30_000);
    expect(screen.getByText(/30 sec$/)).toBeTruthy();
    hidden.mockReturnValue(true);
    act(() => callback([{ isIntersecting: true }]));
    advance(30_000);
    expect(screen.getByText(/30 sec$/)).toBeTruthy();
    hidden.mockReturnValue(false);
    fireEvent(document, new Event('visibilitychange'));
    expect(screen.getByText(/1 min$/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
    const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
    const clock = observers.find(({ observer }) => observer.target?.className === 'ai-tasks-detail-content');
    act(() => clock.callback([{ isIntersecting: true }]));
    advance(30_000);
    expect(detail.getByText('Elapsed 2 min')).toBeTruthy();
    expect(screen.getByText(/Codex · vitals · 1 min$/)).toBeTruthy();
    act(() => receiveAiTasks(off));
    expect(detail.queryByText(/Elapsed/)).toBeNull();
  } finally {
    unmount();
    vi.useRealTimers();
  }
});

const config = { revision: 'rev-1', host: '::', port: 3993, effective_port: 3993,
  health: { timezone: 'UTC' }, calendar: { sources: [] },
  ai: { model: 'model', base_url: 'https://api.openai.com/v1' },
  weather: { city_name: 'Toronto', latitude: 43, longitude: -79 }, agents: {},
  ai_tasks: { enabled: false, codex: true, claude_code: true,
    retention_hours: 12, claude_hooks: { mac: true, other: true } } };

function openSettings(hostSession) {
  return renderEnglish(<AppearanceDialog initialCategory="host" onClose={() => {}} telemetry={{}}
    systemInfo={{ direct_host: true, host_session: hostSession }}
    appearance={{ preferences: { widgets: readOverviewWidgets(null), cardOrder: defaultCardOrder, cardWidths: {} }, updates: {} }}
    deviceSettings={{ hub, devices: [{ device_id: 'mac', name: 'MacBook', online: false }], aliases: {}, defaultDevice: 'hub' }} />);
}

it('saves partial updates with revision and replaces the hook map with all prior entries and edits', async () => {
  receiveAiTasks(snapshot());
  localStorage.setItem('vitals.hostProof', 'fixture-proof');
  const writes = [];
  const fetch = vi.fn(async (url, options) => {
    if (url.pathname !== setupPath) return Response.json({});
    if (options.method !== 'PATCH') return Response.json(config);
    const body = JSON.parse(options.body);
    writes.push({ body, proof: options.headers.get('X-Vitals-Host-Proof') });
    return Response.json({ ...config, revision: 'rev-2', ai_tasks: { ...config.ai_tasks, ...body.ai_tasks } });
  });
  vi.stubGlobal('fetch', fetch);
  openSettings(true);
  const form = within(await screen.findByRole('form', { name: 'AI Task Status' }));
  const toggle = (name) => fireEvent.click(form.getByRole('switch', { name }));
  expect(form.getByRole('switch', { name: 'Enable AI Task Status' }).checked).toBe(false);
  expect(form.getByRole('combobox', { name: 'Task retention' }).value).toBe('12');
  expect(fetch.mock.calls.some(([url]) => url.pathname === monitorPath)).toBe(false);
  toggle('Enable AI Task Status');
  toggle('Codex');
  toggle('Claude Code');
  toggle(/^PC/);
  toggle(/^MacBook/);
  fireEvent.change(form.getByRole('combobox', { name: 'Task retention' }), { target: { value: '48' } });
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([{ body: { revision: 'rev-1', ai_tasks: { enabled: true, codex: false, claude_code: false,
    retention_hours: 48, claude_hooks: { host: true, mac: false, other: true } } }, proof: 'fixture-proof' }]);
  expect(form.getByText('Not installed')).toBeTruthy();
  expect(form.getByText('Hook error · Invalid Claude Code settings')).toBeTruthy();
});

it('reloads a 409, discards the conflicting replacement map and preserves the scalar edit', async () => {
  const fresh = { ...config, revision: 'rev-2', ai_tasks: { ...config.ai_tasks, claude_hooks: { mac: true, added: true } } };
  const writes = [];
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname !== setupPath) return Response.json({});
    if (options.method !== 'PATCH') return Response.json(writes.length ? fresh : config);
    const body = JSON.parse(options.body);
    writes.push(body);
    if (writes.length === 1) return Response.json({ code: 'config_changed' }, { status: 409 });
    return Response.json({ ...fresh, revision: 'rev-3', ai_tasks: { ...fresh.ai_tasks, ...body.ai_tasks } });
  }));
  openSettings(true);
  const form = within(await screen.findByRole('form', { name: 'AI Task Status' }));
  fireEvent.click(form.getByRole('switch', { name: /^MacBook/ }));
  fireEvent.click(form.getByRole('switch', { name: 'Codex' }));
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText(/Settings changed on another device/)).toBeTruthy();
  expect(form.getByRole('switch', { name: /^MacBook/ }).checked).toBe(true);
  expect(form.getByRole('switch', { name: 'Codex' }).checked).toBe(false);
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([
    { revision: 'rev-1', ai_tasks: { claude_hooks: { mac: false, other: true }, codex: false } },
    { revision: 'rev-2', ai_tasks: { codex: false } },
  ]);
});

it('hides host settings and avoids setup or task requests in a remote session', () => {
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal('fetch', fetch);
  openSettings(false);
  expect(screen.queryByRole('tab', { name: 'Host configuration' })).toBeNull();
  expect(screen.queryByRole('form', { name: 'AI Task Status' })).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain(setupPath);
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain(monitorPath);
});

it('includes English translations for AI task state, timing and settings keys', () => {
  for (const key of ['AI 任务', 'AI 任务状态', '开启 AI 任务状态', '需要你 {p1} · 运行中 {p2}', '推断',
    '需要你', '运行中', '异常', '完成 · {p1}', '等待回答', '等待批准', '可能在等待', '可能已中断',
    '最近没有 AI 任务', '没有符合筛选条件的 AI 任务', '此状态由活动记录推断。Codex 不记录等待批准的状态。',
    '{p1} 分钟前', '{p1} 小时前', '耗时 {p1}', '最近活动 {p1}', '已安装', '未安装', 'Claude Code 钩子',
    '任务保留时间', '钩子错误 · {p1}', 'AI 任务状态未开启。请在主机的「设置 → 主机配置」中开启。']) {
    expect(english[key], key).toBeTruthy();
    expect(english[key], key).not.toBe(key);
  }
});
