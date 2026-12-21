import { useState } from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog, OverviewSettings, useAppearance } from '../src/appearance.jsx';
import { readFileSync } from 'node:fs';
import { SettingsSessionContext } from '../src/SettingsForm.jsx';
import { aiTaskTimelinePosition, formatAiTaskAge, formatAiTaskClock, formatAiTaskElapsed, groupAiTasks, receiveAiTasks, refreshAiTasksOnReconnect } from '../src/aiTasks.js';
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
function Overview({ widgets = { ...hidden, 'ai-tasks': true }, deviceId = 'hub', wide = false, onOpenSettings }) {
  return <TodayPage widgets={widgets} cardOrder={['ai-tasks']} cardWidths={{ 'ai-tasks': wide ? 'wide' : 'standard' }} media={{}} hub={hub} peripheralDeviceId={deviceId} onOpenSettings={onOpenSettings} />;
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
    static OPEN = 1;
    static CLOSING = 2;
    readyState = 1;
    constructor() { socket = this; }
    send() {}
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
  act(() => socket.onopen());
  const transfer = (data) => act(() => socket.onmessage({ data: JSON.stringify({ type: 'ai_tasks', ...data }) }));
  transfer(snapshot());
  expect(screen.getByText('No AI tasks in the last 12 hours')).toBeTruthy();
  transfer(snapshot([task('Run diagnostics', 'running')]));
  expect(screen.getByText('Run diagnostics')).toBeTruthy();
  expect(screen.getByText('Running 1')).toBeTruthy();
  transfer(off);
  expect(screen.queryByText('Run diagnostics')).toBeNull();
  expect(screen.getByText(/Enable it under Settings/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
});

it('clears open detail on disable and restores the card with Codex alone', async () => {
  const fetch = vi.fn(async () => Response.json({ enabled: true, available: true, allowed: true, projects: [] }));
  vi.stubGlobal('fetch', fetch);
  receiveAiTasks(off);
  function AutoOverview() {
    const { preferences } = useAppearance();
    return <Overview widgets={{ ...hidden, 'ai-tasks': preferences.widgets['ai-tasks'] }} />;
  }
  await act(async () => renderEnglish(<AutoOverview />));
  const open = () => screen.queryByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) });
  expect(open()).toBeNull();
  act(() => receiveAiTasks(snapshot()));
  fireEvent.click(open());
  expect(screen.getByRole('dialog')).toBeTruthy();
  act(() => receiveAiTasks(off));
  expect(open()).toBeNull();
  expect(screen.queryByRole('dialog')).toBeNull();
  await act(async () => receiveAiTasks({ ...off, codex_tasks_enabled: true }));
  expect(open()).toBeTruthy();
  expect(screen.getByRole('button', { name: 'New Codex task' })).toBeTruthy();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain(monitorPath);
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
  expect(within(widget).getByText('Needs you · 2')).toBeTruthy();
  expect(widget.dataset.needsUser).toBe('true');
  const rows = within(widget).getAllByRole('listitem');
  expect(rows.map(row => row.dataset.state)).toEqual(['needs_user', 'needs_user', 'running']);
  expect(within(rows[0]).getByText('Runner')).toBeTruthy();
  expect(within(rows[0]).getByText('Waiting for approval').dataset.state).toBe('needs_user');
  expect(within(rows[1]).getByText('Older question')).toBeTruthy();
  expect(within(rows[2]).getByText('May be waiting').closest('.ai-task-quiet')).toBeTruthy();
  expect(rows[2].querySelector('.ai-task-live-dot')).toBeNull();
  expect(within(rows[1]).getByText('Waiting for an answer')).toBeTruthy();
  expect(within(rows[0]).getByText('Cx')).toBeTruthy();
});

it('filters grouped details by tool and device, labels inference and restores modal focus', async () => {
  receiveAiTasks(snapshot([
    task('Waiting Codex', 'running', { detail: 'quiet', confidence: 'inferred' }),
    task('Stale Codex', 'error', { detail: 'stale', confidence: 'inferred' }),
    task('Mac approval', 'needs_user', { id: 'claude_code:mac:approval', tool: 'claude_code', device_id: 'mac',
      device_name: 'MacBook', detail: 'approval', client: 'cli', confidence: 'inferred' }),
  ]));
  renderEnglish(<Overview />);
  const opener = screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) });
  opener.focus();
  fireEvent.click(opener);
  const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
  expect(document.activeElement).toBe(detail.getByRole('heading', { name: 'AI Tasks' }).closest('.modal-body'));
  const devices = within(detail.getByRole('group', { name: 'Device' }));
  const all = devices.getByRole('button', { name: 'All devices' });
  const pc = devices.getByRole('button', { name: 'PC · Online' });
  const mac = devices.getByRole('button', { name: 'MacBook · Offline' });
  expect(all.getAttribute('aria-pressed')).toBe('true');
  expect(detail.getByRole('heading', { name: 'Running · 1' })).toBeTruthy();
  expect(detail.getByRole('heading', { name: 'Recently ended · 1' })).toBeTruthy();
  expect(detail.getByText('May have been interrupted')).toBeTruthy();
  expect(detail.getByTitle(/Codex does not log approval waits/)).toBeTruthy();
  expect(detail.getByText(/Codex · Desktop · PC · vitals · Active/)).toBeTruthy();
  const quiet = detail.getByText('May be waiting').closest('.ai-task-quiet');
  expect(quiet.querySelector('.ai-task-live-dot')).toBeNull();
  expect(within(quiet).getByText(/^(?:\d+:)?\d\d:\d\d$/)).toBeTruthy();
  expect(detail.getByText('Mac approval')).toBeTruthy();
  fireEvent.click(pc);
  expect(pc.getAttribute('aria-pressed')).toBe('true');
  expect(all.getAttribute('aria-pressed')).toBe('false');
  fireEvent.click(detail.getByRole('button', { name: 'Claude Code' }));
  expect(detail.getByText('No AI tasks match these filters')).toBeTruthy();
  fireEvent.click(mac);
  expect(detail.getByRole('heading', { name: 'Needs you · 1' })).toBeTruthy();
  expect(detail.getByText('Waiting for approval')).toBeTruthy();
  expect(detail.getByText(/Device offline/)).toBeTruthy();
  expect(detail.getByText(/Inferred · \d+ min idle/)).toBeTruthy();
  expect(detail.getByText('Approve or reply in Claude Code on MacBook and this will update automatically.')).toBeTruthy();
  fireEvent.click(all);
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
  expect(screen.getByText('Needs you · 1')).toBeTruthy();
  const [question, running] = screen.getAllByRole('listitem');
  expect(within(question).getByText('Mac question')).toBeTruthy();
  expect(within(question).getByText('MacBook · vitals')).toBeTruthy();
  expect(within(question).getByText('Device offline')).toBeTruthy();
  expect(within(running).queryByText(/Device offline/)).toBeNull();
  expect(screen.getByText('✓ 2 hr ago')).toBeTruthy();
});

it('keeps the offline warning outside truncated metadata on both card and detail rows', () => {
  const name = 'Long device name '.repeat(10);
  receiveAiTasks(snapshot([task('Remote work', 'running', { device_id: 'mac', device_name: name, project: 'x'.repeat(120) })]));
  renderEnglish(<Overview />);
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
  const warnings = screen.getAllByText('Device offline');
  expect(warnings).toHaveLength(2);
  for (const warning of warnings) {
    expect(warning.closest('.widget-truncate')).toBeNull();
    expect(warning.previousElementSibling.matches('.widget-truncate')).toBe(true);
    expect(warning.previousElementSibling.textContent).toContain(name);
  }
});

it('opens AI settings from Overview for the host and hides the button remotely', () => {
  receiveAiTasks(off);
  const openSettings = vi.fn();
  const { rerender } = renderEnglish(<SettingsSessionContext.Provider value={{ host_session: true }}>
    <Overview onOpenSettings={openSettings} />
  </SettingsSessionContext.Provider>);
  expect(screen.getByText('See what Codex and Claude Code are working on')).toBeTruthy();
  expect(screen.getByText('Reads only session logs. Titles stay in memory only. Off by default.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Enable AI Task Status' }));
  expect(openSettings).toHaveBeenCalledWith('ai');
  rerender(<I18nProvider><SettingsSessionContext.Provider value={{ host_session: false }}>
    <Overview onOpenSettings={openSettings} />
  </SettingsSessionContext.Provider></I18nProvider>);
  expect(screen.queryByRole('button', { name: 'Enable AI Task Status' })).toBeNull();
  expect(screen.getByText('Enable it under Settings → AI Assistant on the host.')).toBeTruthy();
  act(() => receiveAiTasks({ ...snapshot(), retention_hours: 24 }));
  expect(screen.getByText('No AI tasks in the last 24 hours')).toBeTruthy();
});

it('raises only the device list and enable button above the whole-card detail link', () => {
  receiveAiTasks(snapshot());
  const { container } = renderEnglish(<SettingsSessionContext.Provider value={{ host_session: true }}>
    <style>{readFileSync('src/aiTasks.css', 'utf8')}</style>
    <Overview wide onOpenSettings={vi.fn()} />
  </SettingsSessionContext.Provider>);
  const raised = () => [...container.querySelectorAll('.ai-tasks-widget *')]
    .filter(node => Number(getComputedStyle(node).zIndex) > 0);
  expect(raised()).toEqual([container.querySelector('.ai-task-collection-status')]);
  act(() => receiveAiTasks(off));
  expect(raised()).toEqual([screen.getByRole('button', { name: 'Enable AI Task Status' })]);
});

it('shows wide card counts, collection status, client metadata and error before completion', () => {
  receiveAiTasks(snapshot([
    task('Complete', 'completed'), task('Interrupted job', 'error', { detail: 'interrupted' }),
    task('Active Claude', 'running', { tool: 'claude_code', client: 'cli' }),
  ], [host, agent, { device_id: 'idle', device_name: 'Idle PC', online: true, collecting: false }]));
  const { container } = renderEnglish(<Overview wide />);
  const widget = container.querySelector('[data-widget="ai-tasks"]');
  expect(widget.dataset.width).toBe('wide');
  expect(widget.dataset.needsUser).toBeUndefined();
  expect([...widget.querySelectorAll('.ai-task-counts dd')].map(node => node.textContent)).toEqual(['0', '1', '1']);
  expect(within(widget).getByText('PC · Collecting')).toBeTruthy();
  expect(within(widget).getByText('MacBook · Offline')).toBeTruthy();
  expect(within(widget).getByText('Idle PC · Not collecting')).toBeTruthy();
  expect(within(widget).getByText('PC · vitals · CLI')).toBeTruthy();
  expect(within(widget).getByText('CC')).toBeTruthy();
  expect([...widget.querySelectorAll('.ai-task-preview-row')].map(row => row.dataset.state)).toEqual(['running', 'error', 'completed']);
  expect(within(widget).getByText('Interrupted')).toBeTruthy();
});

it('clips timeline bars to the retention window and filters lanes and bars with device and tool chips', () => {
  const now = Date.now();
  const hour = 3_600_000;
  const completed = task('Timeline closed', 'completed', { turn_started_at: now - 9 * hour, ended_at: now - 6 * hour, last_activity_at: now - 6 * hour });
  const running = task('Timeline open', 'running', { turn_started_at: now - 3 * hour, last_activity_at: now,
    tool: 'claude_code', device_id: 'mac', device_name: 'MacBook' });
  expect(aiTaskTimelinePosition(completed, now, 12)).toEqual({ left: 25, width: 25 });
  expect(aiTaskTimelinePosition(running, now, 12)).toEqual({ left: 75, width: 25 });
  expect(aiTaskTimelinePosition({ ...completed, turn_started_at: now - 15 * hour }, now, 12)).toEqual({ left: 0, width: 50 });
  expect(aiTaskTimelinePosition({ ...completed, turn_started_at: null }, now, 12)).toBeNull();
  expect(aiTaskTimelinePosition({ ...completed, turn_started_at: now - 15 * hour, ended_at: now - 13 * hour }, now, 12)).toBeNull();
  vi.useFakeTimers();
  vi.setSystemTime(now);
  try {
    receiveAiTasks(snapshot([completed, running]));
    renderEnglish(<Overview />);
    fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
    const dialog = screen.getByRole('dialog', { name: 'AI Tasks' });
    const timeline = within(dialog.querySelector('.ai-task-timeline'));
    const bar = timeline.getByTitle(/^Timeline closed · Completed/);
    expect(bar.style.getPropertyValue('--ai-bar-left')).toBe('25%');
    expect(bar.style.width).toBe('25%');
    expect(timeline.getByText('Timeline closed · Completed · 3 hr 0 min')).toBeTruthy();
    expect(timeline.getAllByRole('listitem')).toHaveLength(2);
    fireEvent.click(within(dialog).getByRole('button', { name: 'MacBook · Offline' }));
    expect(timeline.getAllByRole('listitem')).toHaveLength(1);
    expect(timeline.queryByTitle(/^Timeline closed/)).toBeNull();
    const active = timeline.getByTitle(/^Timeline open · Running/);
    expect(active.style.getPropertyValue('--ai-bar-left')).toBe('75%');
    expect(active.style.width).toBe('25%');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Codex' }));
    expect(timeline.queryByTitle(/^Timeline open/)).toBeNull();
  } finally { vi.useRealTimers(); }
});

it('packs overlapping turns by start time per device, reuses tracks and dims overflow on track four', () => {
  const now = Date.now();
  const ago = minutes => now - minutes * 60_000;
  const closed = (title, from, to) => task(title, 'completed', { turn_started_at: ago(from), ended_at: ago(to) });
  const live = (title, from) => task(title, 'running', { turn_started_at: ago(from) });
  receiveAiTasks(snapshot([
    live('Later', 15), closed('Overflow', 10, 8), closed('Early', 60, 30),
    live('Fourth', 12), closed('Another overflow', 7, 2), live('Reuse', 30),
    task('Waiting', 'needs_user', { turn_started_at: ago(90) }),
    task('Remote', 'running', { device_id: 'mac', turn_started_at: ago(40) }),
  ]));
  renderEnglish(<Overview />);
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
  const dialog = screen.getByRole('dialog');
  const tracks = id => [...dialog.querySelectorAll(`[data-device="${id}"] .ai-task-timeline-track`)]
    .map(track => [...track.children].map(bar => bar.title.split(' · ')[0]));
  expect(tracks('host')).toEqual([['Waiting'], ['Early', 'Reuse'], ['Later'], ['Fourth', 'Overflow', 'Another overflow']]);
  expect(tracks('mac')).toEqual([['Remote']]);
  expect(dialog.querySelectorAll('.ai-task-timeline-bar[data-overflow]')).toHaveLength(2);
});

it('dates ticks across multiple days but keeps a 24-hour axis compact', () => {
  const now = new Date(2026, 11, 14, 15).getTime();
  vi.useFakeTimers();
  vi.setSystemTime(now);
  try {
    receiveAiTasks({ ...snapshot(), retention_hours: 48 });
    renderEnglish(<Overview />);
    fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
    const axis = screen.getByRole('dialog').querySelector('.ai-task-timeline-axis');
    expect([...axis.querySelectorAll('span > span')].map(node => node.textContent))
      .toEqual(['12/12', '12/13', '12/13', '12/14', '12/14']);
    act(() => receiveAiTasks({ ...snapshot(), retention_hours: 24 }));
    expect(axis.querySelector('span > span')).toBeNull();
    expect(axis.children).toHaveLength(5);
  } finally { vi.useRealTimers(); }
});

it('reveals extra ended tasks on demand and resets the limit when filters change', () => {
  receiveAiTasks(snapshot(Array.from({ length: 7 }, (_, index) => task(`Ended ${index}`, 'completed'))));
  renderEnglish(<Overview />);
  fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
  const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
  expect(detail.getByText('Needs you 0 · Running 0 · Ended (last 12 hr) 7')).toBeTruthy();
  expect(detail.queryByText('Ended 6')).toBeNull();
  const group = within(detail.getByRole('heading', { name: 'Recently ended · 7' }).closest('section'));
  expect(group.getAllByRole('listitem')).toHaveLength(5);
  fireEvent.click(group.getByRole('button', { name: 'Show 2 more' }));
  expect(group.getAllByRole('listitem')).toHaveLength(7);
  fireEvent.click(detail.getByRole('button', { name: 'Codex' }));
  expect(group.getAllByRole('listitem')).toHaveLength(5);
});

it.each([false, true])('omits the live pulse class only when reduced motion is requested (%s)', reduced => {
  vi.stubGlobal('matchMedia', vi.fn(media => ({ media, matches: reduced && media === '(prefers-reduced-motion: reduce)',
    addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })));
  receiveAiTasks(snapshot([task('Live task', 'running')]));
  const { container } = renderEnglish(<Overview />);
  expect(container.querySelector('.ai-task-live-dot').classList.contains('ai-task-pulse')).toBe(!reduced);
});

it('formats elapsed and completion age and stops the elapsed clock offscreen or in a hidden tab', () => {
  const running = task('Timed task', 'running');
  const completed = task('Closed task', 'completed');
  expect(formatAiTaskElapsed(running, start + 3_780_000)).toBe('1 hr 3 min');
  expect(formatAiTaskClock(running, start + 3_782_000)).toBe('1:03:02');
  expect(formatAiTaskClock(running, start + 3_000)).toBe('00:03');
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
    advance(999);
    expect(screen.getByText('00:00')).toBeTruthy();
    advance(1);
    expect(screen.getByText('00:01')).toBeTruthy();
    act(() => callback([{ isIntersecting: false }]));
    advance(30_000);
    expect(screen.getByText('00:01')).toBeTruthy();
    hidden.mockReturnValue(true);
    act(() => callback([{ isIntersecting: true }]));
    advance(30_000);
    expect(screen.getByText('00:01')).toBeTruthy();
    hidden.mockReturnValue(false);
    fireEvent(document, new Event('visibilitychange'));
    expect(screen.getByText('01:01')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: t('查看{p1}详情', { p1: 'AI Tasks' }) }));
    const detail = within(screen.getByRole('dialog', { name: 'AI Tasks' }));
    const clock = observers.find(({ observer }) => observer.target?.className === 'ai-tasks-detail-content');
    act(() => clock.callback([{ isIntersecting: true }]));
    advance(30_000);
    expect(detail.getByText('01:31')).toBeTruthy();
    expect(screen.getByText('01:01')).toBeTruthy();
    act(() => receiveAiTasks(off));
    expect(detail.queryByText('01:31')).toBeNull();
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

function openSettings(hostSession, initialCategory = 'ai', onClose = () => {}) {
  return renderEnglish(<AppearanceDialog initialCategory={initialCategory} onClose={onClose} telemetry={{}}
    systemInfo={{ direct_host: true, host_session: hostSession }}
    appearance={{ preferences: { widgets: readOverviewWidgets(null), cardOrder: defaultCardOrder, cardWidths: {} }, updates: {} }}
    deviceSettings={{ hub, devices: [{ device_id: 'mac', name: 'MacBook', online: false }], aliases: {}, defaultDevice: 'hub' }} />);
}

const phone = { node_id: 'p', name: 'Phone' };

function taskSettingsApi() {
  const writes = [];
  const paths = [];
  let saved = { ...config, codex_tasks: { enabled: true, devices: [], projects: [] } };
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname.endsWith('/devices')) return Response.json({ devices: [{ ...phone, online: true }] });
    if (url.pathname.endsWith('/check-project')) {
      const { path } = JSON.parse(options.body);
      paths.push(path);
      return path === 'bad' ? Response.json({ detail: 'Invalid folder' }, { status: 422 })
        : Response.json({ path: path.toUpperCase(), name: 'Repo' });
    }
    if (url.pathname !== setupPath) return Response.json({ content: 'Fixture instructions' });
    if (options.method === 'PATCH') {
      const patch = JSON.parse(options.body);
      writes.push(patch);
      saved = { ...saved, revision: 'rev-2', ai_tasks: { ...saved.ai_tasks, ...patch.ai_tasks },
        codex_tasks: { ...saved.codex_tasks, ...patch.codex_tasks } };
    }
    return Response.json(saved);
  }));
  return { writes, paths };
}

it('saves both sections in one revisioned PATCH and checks a typed folder before either is saved', async () => {
  const { writes, paths } = taskSettingsApi();
  openSettings(true);
  const phoneSwitch = await screen.findByRole('switch', { name: 'Phone' });
  const save = screen.getByRole('button', { name: 'Save' });
  expect(save.disabled).toBe(true);
  fireEvent.click(phoneSwitch);
  expect(save.disabled).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Install hooks on PC when saved' }));
  const input = screen.getByRole('textbox', { name: 'Folder path' });
  fireEvent.change(input, { target: { value: 'bad' } });
  fireEvent.click(save);
  await screen.findByText('Invalid folder');
  expect(input.getAttribute('aria-invalid')).toBe('true');
  expect(input.value).toBe('bad');
  expect(writes).toEqual([]);
  expect(screen.getByText('You have unsaved changes')).toBeTruthy();
  fireEvent.change(input, { target: { value: 'd:\\repo ' } });
  fireEvent.click(save);
  await screen.findByText('Saved');
  expect(input.value).toBe('');
  expect(paths).toEqual(['bad', 'd:\\repo']);
  expect(writes).toEqual([{ revision: 'rev-1', ai_tasks: { claude_hooks: { ...config.ai_tasks.claude_hooks, host: true } },
    codex_tasks: { devices: [phone], projects: [{ id: expect.any(String), name: 'Repo', path: 'D:\\REPO' }] } }]);
  expect(save.disabled).toBe(true);
  expect(screen.queryByText('You have unsaved changes')).toBeNull();
  fireEvent.change(input, { target: { value: 'D:\\Repo' } });
  expect(screen.queryByText('Saved')).toBeNull();
  fireEvent.click(save);
  await screen.findByText(t('已添加此文件夹。'));
  expect(writes).toHaveLength(1);
  fireEvent.change(input, { target: { value: '' } });
  fireEvent.click(phoneSwitch);
  fireEvent.click(save);
  await waitFor(() => expect(writes[1]).toEqual({ revision: 'rev-2', codex_tasks: { devices: [] } }));
});

it('protects a pending folder on tab, keyboard, notification shortcut, Escape and close', async () => {
  const { writes } = taskSettingsApi();
  const close = vi.fn();
  openSettings(true, 'ai', close);
  const input = await screen.findByRole('textbox', { name: 'Folder path' });
  fireEvent.change(input, { target: { value: 'pending' } });
  expect(screen.getByRole('button', { name: 'Save' }).disabled).toBe(false);
  for (const attempt of [
    () => fireEvent.click(screen.getByRole('tab', { name: t('关于') })),
    () => fireEvent.keyDown(screen.getByRole('tablist'), { key: 'ArrowDown' }),
    () => fireEvent.click(screen.getByText('Open notification settings')),
    () => fireEvent.keyDown(document, { key: 'Escape' }),
  ]) {
    attempt();
    expect(screen.getByText('Discard unsaved changes and leave?')).toBeTruthy();
    fireEvent.click(screen.getByText('Keep editing'));
    expect(input.value).toBe('pending');
    expect(close).not.toHaveBeenCalled();
  }
  fireEvent.click(screen.getByRole('button', { name: t('关闭窗口') }));
  fireEvent.click(screen.getByText('Discard and leave'));
  expect(close).toHaveBeenCalledOnce();
  expect(writes).toEqual([]);
});

it('can discard an upper section edit and go to another category', async () => {
  const { writes } = taskSettingsApi();
  openSettings(true);
  fireEvent.click(await screen.findByRole('switch', { name: 'Enable AI Task Status' }));
  fireEvent.click(screen.getByRole('tab', { name: t('壁纸') }));
  fireEvent.click(screen.getByText('Discard and leave'));
  expect(screen.getByRole('tab', { name: t('壁纸') }).getAttribute('aria-selected')).toBe('true');
  expect(writes).toEqual([]);
});

it('saves phone notifications independently of collection and links to the existing channel settings', async () => {
  const push = { enabled: false, needs_user: true, completed: true, error: true };
  const saved = { ...config, ai_tasks: { ...config.ai_tasks, push }, webhook: { kind: 'disabled', timeout_seconds: 5 } };
  const writes = [];
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname === '/api/alerts/settings') return Response.json({ enabled: {}, cooldown_seconds: 60 });
    if (url.pathname === '/api/alerts/task') return Response.json({ source: 'auto', high_percent: 70,
      low_percent: 20, high_seconds: 60, low_seconds: 30 });
    if (url.pathname !== setupPath) return Response.json({ content: 'Fixture instructions' });
    if (options.method === 'PATCH') {
      const patch = JSON.parse(options.body);
      writes.push(patch);
      return Response.json({ ...saved, ai_tasks: { ...saved.ai_tasks, ...patch.ai_tasks } });
    }
    return Response.json(saved);
  }));
  openSettings(true);
  const group = within(await screen.findByRole('group', { name: 'Phone notifications' }));
  expect(group.getByText('No push channel configured')).toBeTruthy();
  expect(group.getByText(/Bark server.*project name and device name.*Commands and conversations/)).toBeTruthy();
  expect(group.getByText(/at least 2 minutes/)).toBeTruthy();
  expect(group.getByText(/after 15 seconds/)).toBeTruthy();
  const switches = group.getAllByRole('switch');
  expect(switches.map(input => input.checked)).toEqual([false, true, true, true]);
  expect(switches.map(input => input.disabled)).toEqual([false, true, true, true]);
  fireEvent.click(switches[0]);
  fireEvent.click(group.getByRole('switch', { name: 'Task completed' }));
  fireEvent.click(within(screen.getByRole('form', { name: 'AI Task Status' })).getByRole('button', { name: 'Save' }));
  await screen.findByText('Saved');
  expect(writes).toEqual([{ revision: 'rev-1', ai_tasks: { push: { ...push, enabled: true, completed: false } } }]);
  fireEvent.click(group.getByRole('button', { name: 'Open notification settings' }));
  expect(await screen.findByRole('form', { name: 'Push notifications' })).toBeTruthy();
});

it('shows a configured push channel without the setup link', async () => {
  vi.stubGlobal('fetch', vi.fn(async url => Response.json(url.pathname === setupPath
    ? { ...config, webhook: { kind: 'bark' } } : { content: 'Fixture instructions' })));
  openSettings(true);
  expect(await screen.findByText('Push channel configured')).toBeTruthy();
  expect(screen.queryByText('Open notification settings')).toBeNull();
});

it('saves partial updates with revision and replaces the hook map with all prior entries and edits', async () => {
  receiveAiTasks(snapshot());
  localStorage.setItem('vitals.hostProof', 'fixture-proof');
  const writes = [];
  const fetch = vi.fn(async (url, options) => {
    if (url.pathname === '/api/ai/instructions') return Response.json({ content: 'Fixture instructions' });
    if (url.pathname !== setupPath) return Response.json({});
    if (options.method !== 'PATCH') return Response.json(config);
    const body = JSON.parse(options.body);
    writes.push({ body, proof: options.headers.get('X-Vitals-Host-Proof') });
    return Response.json({ ...config, revision: 'rev-2', ai_tasks: { ...config.ai_tasks, ...body.ai_tasks } });
  });
  vi.stubGlobal('fetch', fetch);
  openSettings(true, 'host');
  await screen.findByRole('heading', { name: t('多设备配对') });
  expect(screen.queryByRole('form', { name: 'AI Task Status' })).toBeNull();
  fireEvent.click(screen.getByRole('tab', { name: t('AI 助手') }));
  const form = within(await screen.findByRole('form', { name: 'AI Task Status' }));
  expect(form.getByText(/Session logs stay on each device.*through the host.*never writes it to disk/)).toBeTruthy();
  expect(form.getByText(/previously turned it off in Edit layout/)).toBeTruthy();
  const toggle = (name) => fireEvent.click(form.getByRole('switch', { name }));
  expect(form.getByRole('switch', { name: 'Enable AI Task Status' }).checked).toBe(false);
  expect(form.getByRole('switch', { name: 'Codex' }).disabled).toBe(true);
  expect(form.getByRole('switch', { name: 'Claude Code' }).disabled).toBe(true);
  const retentionGroup = within(form.getByRole('group', { name: t('保留已结束的任务') }));
  expect(retentionGroup.getAllByRole('button').map(button => button.textContent)).toEqual([6, 12, 24].map(p1 => t('{p1} 小时', { p1 })));
  expect(retentionGroup.getByRole('button', { name: t('{p1} 小时', { p1: 12 }) }).getAttribute('aria-pressed')).toBe('true');
  expect(fetch.mock.calls.some(([url]) => url.pathname === monitorPath)).toBe(false);
  toggle('Enable AI Task Status');
  toggle('Codex');
  toggle('Claude Code');
  fireEvent.click(form.getByRole('button', { name: t('保存时安装{p1}的钩子', { p1: 'PC' }) }));
  fireEvent.click(form.getByRole('button', { name: t('保存时移除{p1}的钩子', { p1: 'MacBook' }) }));
  fireEvent.click(retentionGroup.getByRole('button', { name: t('{p1} 小时', { p1: 24 }) }));
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([{ body: { revision: 'rev-1', ai_tasks: { enabled: true, codex: false, claude_code: false,
    retention_hours: 24, claude_hooks: { host: true, mac: false, other: true } } }, proof: 'fixture-proof' }]);
  expect(form.getByText(t('Claude Code 钩子：{p1}', { p1: t('未安装') }))).toBeTruthy();
  expect(form.getByText(t('Claude Code 钩子：{p1}', { p1: 'Hook error · Invalid Claude Code settings' }))).toBeTruthy();
});

it('reloads a 409, discards the conflicting replacement map and preserves the scalar edit', async () => {
  const fresh = { ...config, revision: 'rev-2', ai_tasks: { ...config.ai_tasks, claude_hooks: { mac: true, added: true } } };
  const writes = [];
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname === '/api/ai/instructions') return Response.json({ content: 'Fixture instructions' });
    if (url.pathname !== setupPath) return Response.json({});
    if (options.method !== 'PATCH') return Response.json(writes.length ? fresh : config);
    const body = JSON.parse(options.body);
    writes.push(body);
    if (writes.length === 1) return Response.json({ code: 'config_changed' }, { status: 409 });
    return Response.json({ ...fresh, revision: 'rev-3', ai_tasks: { ...fresh.ai_tasks, ...body.ai_tasks } });
  }));
  openSettings(true);
  const form = within(await screen.findByRole('form', { name: 'AI Task Status' }));
  fireEvent.click(form.getByRole('button', { name: t('保存时移除{p1}的钩子', { p1: 'MacBook' }) }));
  fireEvent.click(form.getByRole('switch', { name: 'Enable AI Task Status' }));
  fireEvent.click(form.getByRole('switch', { name: 'Codex' }));
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText(/Settings changed on another device/)).toBeTruthy();
  expect(form.getByRole('button', { name: t('保存时移除{p1}的钩子', { p1: 'MacBook' }) })).toBeTruthy();
  expect(form.getByRole('switch', { name: 'Codex' }).checked).toBe(false);
  fireEvent.click(form.getByRole('button', { name: 'Save' }));
  expect(await form.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([
    { revision: 'rev-1', ai_tasks: { enabled: true, claude_hooks: { mac: false, other: true }, codex: false } },
    { revision: 'rev-2', ai_tasks: { enabled: true, codex: false } },
  ]);
});

it('hides host settings and avoids setup or task requests in a remote session', () => {
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal('fetch', fetch);
  openSettings(false);
  expect(screen.queryByRole('tab', { name: 'Host configuration' })).toBeNull();
  expect(screen.queryByRole('tab', { name: t('AI 助手') })).toBeNull();
  expect(screen.queryByRole('form', { name: 'AI Task Status' })).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain(setupPath);
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain(monitorPath);
});

it('shows legacy retention and collecting, inactive and offline device states', async () => {
  const legacy = { ...config, ai_tasks: { ...config.ai_tasks, enabled: true, retention_hours: 48 } };
  const inactive = { device_id: 'idle', device_name: 'Idle laptop', online: true, collecting: false,
    hooks: { desired: true, installed: true, error: null } };
  receiveAiTasks(snapshot([task('Fixture task', 'running'), task('Fixture completed', 'completed')], [host, agent, inactive]));
  vi.stubGlobal('fetch', vi.fn(async url => Response.json(url.pathname === setupPath ? legacy : { content: 'Fixture instructions' })));
  openSettings(true);
  const form = within(await screen.findByRole('form', { name: 'AI Task Status' }));
  const retentionGroup = within(form.getByRole('group', { name: t('保留已结束的任务') }));
  expect(retentionGroup.getAllByRole('button').map(button => button.textContent)).toEqual([6, 12, 24, 48].map(p1 => t('{p1} 小时', { p1 })));
  expect(retentionGroup.getByRole('button', { name: t('{p1} 小时', { p1: 48 }) }).getAttribute('aria-pressed')).toBe('true');
  expect(form.getByText(t('采集中 · {p1} 个任务', { p1: 2 }))).toBeTruthy();
  expect(form.getByText(t('未采集'))).toBeTruthy();
  expect(form.getByText(t('离线'))).toBeTruthy();
  expect(form.getByText(t('（主机）').trim())).toBeTruthy();
  expect(form.getByText(t('Claude Code 钩子：{p1}', { p1: t('已安装') }))).toBeTruthy();
});

it('includes English translations for AI task state, timing and settings keys', () => {
  for (const key of ['AI 任务', 'AI 任务状态', '开启 AI 任务状态', '需要你 {p1} · 运行中 {p2}', '推断',
    '需要你', '运行中', '异常', '完成 · {p1}', '等待回答', '等待批准', '可能在等待', '可能已中断',
    '最近没有 AI 任务', '没有符合筛选条件的 AI 任务', '此状态由活动记录推断。Codex 不记录等待批准的状态。',
    '{p1} 分钟前', '{p1} 小时前', '耗时 {p1}', '最近活动 {p1}', '已安装', '未安装', 'Claude Code 钩子',
    '任务保留时间', '钩子错误 · {p1}', 'AI 任务状态未开启。请在主机的「设置 → 主机配置」中开启。',
    '{p1} 项需要你', '最近 {p1} 小时没有 AI 任务', '在主机的设置 → AI 助手中开启',
    '采集中', '未采集', '推断 · {p1} 分钟无动静', '显示另外 {p1} 条', '最近结束', '用时 {p1}',
    '需要你 {p1} · 运行中 {p2} · 最近 {p3} 小时结束 {p4}', '保留已结束的任务']) {
    expect(english[key], key).toBeTruthy();
    expect(english[key], key).not.toBe(key);
  }
});
