import { readFileSync } from 'node:fs';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import AiTasksDetail from '../src/AiTasksDetail.jsx';
import { KeyIcon, LiveReadout } from '../src/deckTiles.jsx';
import { deckTaskState, TaskReadout } from '../src/DeckAiTasks.jsx';
import { receiveAiTasks } from '../src/aiTasks.js';
import { setLocale, t } from '../src/i18n/messages.js';
import english from '../src/i18n/en-US.js';

const now = Date.now();
const row = { id: 'codex:host:abc', managed: true, revision: 1, state: 'needs_user', detail: 'approval',
  tool: 'codex', project: 'Demo', device_id: 'host', device_name: 'PC', title: 'Build', client: 'vitals',
  turn_started_at: now - 720000, last_activity_at: now };
const frame = (...tasks) => ({ enabled: true, codex_tasks_enabled: true, devices: [], retention_hours: 12, tasks });
const tile = { kind: 'live', title: '', live: 'ai_tasks', steps: [], color: 'slate', span: 1 };
const layout = { scenes: [{ id: 'main', title: 'Main', grid: '3x2', tiles: [tile, null, null, null, null, null] }] };
const hub = { device_id: 'hub', name: 'PC', online: true };
const device = { device_id: 'mac', name: 'Studio', online: true, os: 'macos', snapshot: { name: 'Studio' } };
const requests = () => fetch.mock.calls.map(([url]) => url.pathname).filter(path => /ai-tasks|codex-tasks|ai\/usage|deck\/run/.test(path));
const renderDeck = () => render(<DeckPage close={() => {}} hub={hub} defaultDevice="mac" devices={[device]}
  focus={{ running: false }} refreshDevices={() => {}} />);
let allowed;
beforeEach(() => {
  setLocale('en-US');
  allowed = true;
  vi.stubGlobal('EventSource', class { close() {} });
  vi.stubGlobal('fetch', vi.fn(async url => {
    switch (url.pathname) {
      case '/api/deck': return Response.json({ revision: 1, device: 'mac', source: 'mac', layout });
      case '/api/deck/catalog': return Response.json({ actions: [], launchers: [], plugins: [] });
      case '/api/deck/scene/active': return Response.json({ revision: 1, target: 'mac', scene: null, generation: 'initial' });
      case '/api/codex-tasks/access': return Response.json({ enabled: true, allowed });
      case '/api/codex-tasks/abc': return Response.json({ ...row, id: 'abc', started_at: now, steps: [], history: [],
        prompt: 'Private prompt', request: { id: 'r', kind: 'command', command: 'echo test', decisions: ['accept'] } });
      default: return Response.json({});
    }
  }));
});

it('prioritizes confirmed requests, errors, running and recent completions, ignoring interrupts', () => {
  const state = (...tasks) => deckTaskState(frame(...tasks), now);
  const quiet = { ...row, detail: 'quiet', confidence: 'inferred' };
  const done = { ...row, state: 'completed', ended_at: now - 1000 };
  const error = { ...row, state: 'error', detail: 'failed' };
  expect(state()).toMatchObject({ state: 'idle', value: 0 });
  expect(state({ ...error, detail: 'interrupted' }).state).toBe('idle');
  expect(state(done)).toMatchObject({ state: 'completed', hint: 'Completed · Demo' });
  expect(state({ ...done, ended_at: now - 1800000 }).state).toBe('idle');
  expect(state(quiet, done, { ...row, state: 'running', turn_started_at: now }))
    .toMatchObject({ state: 'running', value: 2, hint: 'Longest 12 min' });
  expect(state(quiet, error, done).state).toBe('error');
  expect(state(row, quiet, error, done)).toMatchObject({ state: 'needs_user', value: 1, hint: 'Needs approval' });
  expect(state(row, row).value).toBe(2);
  expect(state({ ...row, detail: 'question' }).hint).toBe('Needs an answer');
  expect(deckTaskState({ ...frame(), enabled: false, codex_tasks_enabled: false }, now).state).toBe('off');
});

it('shows a possible interruption only when no higher-priority task is visible', () => {
  const stale = { ...row, id: 'stale', state: 'error', detail: 'stale', project: 'Old' };
  const state = (...tasks) => deckTaskState(frame(stale, ...tasks), now);
  const done = { ...row, id: 'fresh', state: 'completed', detail: null, ended_at: now - 1000 };
  const fallback = { state: 'error', value: '!', hint: 'May have been interrupted · Old' };
  expect(state()).toEqual(fallback);
  expect(state({ ...row, state: 'running' }).state).toBe('running');
  expect(state(done)).toMatchObject({ state: 'completed', hint: 'Completed · Demo' });
  expect(state({ ...done, ended_at: now - 1800000 })).toEqual(fallback);
  expect(state({ ...row, state: 'error', detail: 'failed', ended_at: now - 2000 }).hint).toBe('Error · Demo');
  expect(state(row).state).toBe('needs_user');
  render(<AiTasksDetail resource={{ data: frame(done) }} title="AI Tasks" />);
  expect(state(done)).toEqual(fallback);
});

it('uses the same automatic bot icon on both faces and keeps quota distinct', () => {
  const view = render(<><KeyIcon tile={tile} state={{}} /><LiveReadout tile={tile} readings={{}} preview />
    <KeyIcon tile={{ ...tile, live: 'ai' }} state={{}} /></>);
  expect(view.container.querySelectorAll('.lucide-bot')).toHaveLength(2);
  expect(view.container.querySelectorAll('.lucide-sparkles')).toHaveLength(1);
});

it('acknowledges the completion seen in a direct sheet without hiding simultaneous or later completions', async () => {
  receiveAiTasks(frame(row));
  renderDeck();
  const key = await screen.findByRole('button', { name: /AI Tasks.*Needs approval/ });
  fireEvent.click(key);
  await screen.findByText('Private prompt');
  const done = { ...row, state: 'completed', detail: null, ended_at: now, revision: 2 };
  const other = { ...done, id: 'codex:host:second', project: 'Second' };
  const serve = fetch.getMockImplementation();
  fetch.mockImplementation(async (url, options) => url.pathname === '/api/codex-tasks/abc'
    ? Response.json({ ...done, id: 'abc', started_at: now, steps: [], history: [], prompt: 'Finished task' })
    : serve(url, options));
  act(() => receiveAiTasks(frame(done, other)));
  await screen.findByText('Finished task');
  fireEvent.click(screen.getByRole('button', { name: 'Close' }));
  expect(within(key).getByText('Completed · Second')).toBeTruthy();
  expect(deckTaskState(frame(done), now).state).toBe('idle');
  expect(deckTaskState(frame({ ...done, ended_at: now + 1 }), now + 1).state).toBe('completed');
});

it('leaves collapsed, filtered and covered completions unseen until their rows are viewed', () => {
  const done = Array.from({ length: 6 }, (_, index) => ({ ...row, managed: false, id: 'list' + index,
    title: 'Task ' + index, detail: null, state: 'completed', ended_at: now }));
  const list = (tasks, covered = false) => <AiTasksDetail resource={{ data: frame(...tasks) }} title="AI Tasks" covered={covered} />;
  const view = render(list(done, true));
  const state = task => deckTaskState(frame(task), now).state;
  expect(state(done[0])).toBe('completed');
  view.rerender(list(done));
  expect(state(done[0])).toBe('idle');
  expect(state(done[5])).toBe('completed');
  fireEvent.click(screen.getByRole('button', { name: 'Codex' }));
  const filtered = { ...done[0], id: 'filtered', tool: 'claude_code' };
  view.rerender(list([filtered]));
  expect(state(filtered)).toBe('completed');
  fireEvent.click(screen.getByRole('button', { name: 'Claude Code' }));
  expect(state(filtered)).toBe('idle');
});

it('updates a mounted key on acknowledgement without another telemetry frame or request', () => {
  const done = { ...row, id: 'visible', state: 'completed', ended_at: now };
  const data = frame(done);
  receiveAiTasks(data);
  const key = render(<TaskReadout />);
  expect(key.container.textContent).toContain('Completed · Demo');
  render(<AiTasksDetail title="AI Tasks" resource={{ data }} />);
  expect(key.container.textContent).toContain('No tasks');
  expect(fetch).not.toHaveBeenCalled();
});

it('acknowledges only intersecting completion rows and ignores late callbacks', () => {
  const observers = [];
  vi.stubGlobal('IntersectionObserver', class {
    constructor(callback) { observers.push((...states) => callback(states.map(isIntersecting => ({ isIntersecting })))); }
    observe() {}
    disconnect() {}
  });
  const done = { ...row, id: 'onscreen', state: 'completed', ended_at: now };
  const hidden = { ...done, id: 'offscreen' };
  const view = render(<AiTasksDetail title="AI Tasks" resource={{ data: frame(done, hidden) }} />);
  expect(deckTaskState(frame(done), now).state).toBe('completed');
  // Equal timestamps sort by ID, so the offscreen row comes first.
  observers[0](true, false);
  observers[1](false, true);
  expect(deckTaskState(frame(done), now).state).toBe('idle');
  view.unmount();
  observers[0](true);
  expect(deckTaskState(frame(hidden), now).state).toBe('completed');
});

it('starts a minute clock only for a visible running key and never reads a snapshot', () => {
  let observe;
  vi.stubGlobal('IntersectionObserver', class {
    constructor(callback) { observe = visible => callback([{ isIntersecting: visible }]); }
    observe() {}
    disconnect() {}
  });
  const interval = vi.spyOn(window, 'setInterval');
  const clear = vi.spyOn(window, 'clearInterval');
  receiveAiTasks(frame());
  render(<TaskReadout />);
  expect(interval).not.toHaveBeenCalled();
  act(() => receiveAiTasks(frame({ ...row, state: 'running' })));
  expect(interval).not.toHaveBeenCalled();
  act(() => observe(true));
  expect(interval).toHaveBeenCalledWith(expect.any(Function), 60000);
  act(() => observe(false));
  expect(clear).toHaveBeenCalledWith(interval.mock.results[0].value);
  expect(fetch).not.toHaveBeenCalled();
});

it('opens a single managed request in zen with collection off, without executing an action', async () => {
  localStorage.setItem('vitals.deck.zen', '1');
  receiveAiTasks({ ...frame(row), enabled: false });
  renderDeck();
  const key = await screen.findByRole('button', { name: /AI Tasks.*Needs approval/ });
  expect(requests()).toEqual([]);
  fireEvent.click(key);
  await screen.findByText('Private prompt');
  expect(document.querySelector('.ai-tasks-detail-content')).toBeNull();
  expect(requests()).toEqual(['/api/codex-tasks/access', '/api/codex-tasks/abc']);
  expect(fetch.mock.calls.some(([, opt]) => opt.method === 'POST' && opt.body?.includes('decision'))).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Close' }));
  expect(screen.queryByText('Private prompt')).toBeNull();
});

it.each(['several', 'unmanaged', 'denied', 'off', 'completed'])('uses the status list for %s', async mode => {
  allowed = mode !== 'denied';
  const other = { ...row, id: 'other', managed: false, title: 'Other' };
  const data = mode === 'unmanaged' ? frame(other) : mode === 'several' ? frame(row, other)
    : mode === 'off' ? { ...frame(), enabled: false, codex_tasks_enabled: false }
    : mode === 'completed' ? frame({ ...other, state: 'completed', ended_at: now, detail: null }) : frame(row);
  receiveAiTasks(data);
  renderDeck();
  const key = await screen.findByRole('button', { name: /AI Tasks/ });
  expect(requests()).toEqual([]);
  fireEvent.click(key);
  await screen.findByRole('dialog', { name: /AI Tasks/ });
  expect(requests()).toEqual(['several', 'denied'].includes(mode) ? ['/api/codex-tasks/access'] : []);
  expect(screen.queryByText('Private prompt')).toBeNull();
  if (mode === 'denied') expect(screen.queryByRole('button', { name: /Build/ })).toBeNull();
  if (mode === 'completed') {
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(within(key).getByText('No tasks')).toBeTruthy();
  }
});

it('previews the single key in the editor and keeps quota distinct', async () => {
  receiveAiTasks(frame());
  renderDeck();
  const key = await screen.findByRole('button', { name: /AI Tasks/ });
  fireEvent.click(screen.getByRole('button', { name: 'Edit Deck' }));
  expect(within(key).getByText('Needs approval')).toBeTruthy();
  fireEvent.click(key);
  expect(screen.getByRole('option', { name: 'AI Quota' }).value).toBe('ai');
  expect(screen.getByRole('option', { name: 'AI Tasks' }).value).toBe('ai_tasks');
  expect(screen.getByText(/never approves requests/)).toBeTruthy();
  expect(requests()).toEqual([]);
});

it('translates change and key messages and retains Chinese source labels', () => {
  for (const name of ['CodexChanges', 'DeckAiTasks']) {
    const source = readFileSync('src/' + name + '.jsx', 'utf8');
    for (const [, key] of source.matchAll(/'([^'\n]*[\u4e00-\u9fff][^'\n]*)'/g)) {
      if (key === 'Codex 任务已关闭。') continue;
      expect(english[key], key).toBeTruthy();
      expect(t(key)).not.toMatch(/[\u4e00-\u9fff]/);
    }
  }
  setLocale('zh-CN');
  expect(deckTaskState(frame(row), now).hint).toBe('等你批准');
  expect(t('AI 额度')).toBe('AI 额度');
  expect(t('这次任务')).toBe('这次任务');
});
