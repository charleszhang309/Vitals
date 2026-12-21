import { act, fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { OverviewSettings, useAppearance } from '../src/appearance.jsx';
import { receiveAiTasks } from '../src/aiTasks.js';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';
import { readOverviewWidgets } from '../src/overviewCards.js';
import { useTelemetry } from '../src/useTelemetry.js';

it.each([
  [true, undefined, true],
  [true, false, false],
  [false, undefined, false],
  [false, true, true],
])('resolves AI collection %s and widget preference %s to visibility %s', (enabled, preference, visible) => {
  const widgets = readOverviewWidgets({ widgets: { 'ai-tasks': preference } }, enabled);
  expect(widgets['ai-tasks']).toBe(visible);
  expect(widgets.peripherals).toBe(false);
});

it('auto-shows from the shared live state without persisting an implicit layout choice', async () => {
  const storageKey = 'pcc-appearance';
  const snapshot = enabled => ({ enabled, retention_hours: 12, tasks: [], devices: [], updated_at: 1 });
  const fetch = vi.fn(async url => Response.json(url.pathname === '/api/ai-tasks' ? snapshot(false) : {}));
  vi.stubGlobal('fetch', fetch);
  function Layout() {
    const appearance = useAppearance();
    return <OverviewSettings appearance={appearance} />;
  }
  await act(async () => render(<I18nProvider><Layout /></I18nProvider>));
  const ai = screen.getByRole('switch', { name: t('显示{p1}', { p1: t('AI 任务') }) });
  expect(ai.checked).toBe(false);
  expect(fetch.mock.calls.filter(([url]) => url.pathname === '/api/ai-tasks')).toHaveLength(0);
  expect(JSON.parse(localStorage.getItem(storageKey)).widgets).not.toHaveProperty('ai-tasks');
  fireEvent.click(screen.getByRole('switch', { name: t('显示{p1}', { p1: t('天气') }) }));
  expect(JSON.parse(localStorage.getItem(storageKey)).widgets).not.toHaveProperty('ai-tasks');
  act(() => receiveAiTasks(snapshot(true)));
  expect(ai.checked).toBe(true);
  act(() => receiveAiTasks(snapshot(false)));
  expect(ai.checked).toBe(false);
  act(() => receiveAiTasks(snapshot(true)));
  fireEvent.click(ai);
  expect(JSON.parse(localStorage.getItem(storageKey)).widgets['ai-tasks']).toBe(false);
  act(() => receiveAiTasks(snapshot(false)));
  act(() => receiveAiTasks(snapshot(true)));
  expect(ai.checked).toBe(false);
  fireEvent.click(ai);
  act(() => receiveAiTasks(snapshot(false)));
  expect(ai.checked).toBe(true);
  expect(JSON.parse(localStorage.getItem(storageKey)).widgets['ai-tasks']).toBe(true);
  expect(fetch.mock.calls.filter(([url]) => url.pathname === '/api/ai-tasks')).toHaveLength(0);
});

it('uses only socket frames for automatic visibility across initial connection and reconnects', async () => {
  let socket;
  vi.stubGlobal('WebSocket', class {
    static OPEN = 1;
    static CLOSING = 2;
    readyState = 1;
    constructor() { socket = this; }
    send() {}
    close() { this.readyState = 3; }
  });
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal('fetch', fetch);
  function OutsideOverview() {
    useTelemetry();
    const { preferences } = useAppearance();
    return <output>{String(preferences.widgets['ai-tasks'])}</output>;
  }
  await act(async () => render(<OutsideOverview />));
  const frame = data => socket.onmessage({ data: JSON.stringify(data) });
  const metrics = { timestamp: new Date().toISOString(), cpu: {}, memory: {}, gpus: [] };
  const connect = (initial, enabled) => act(() => {
    if (!initial) {
      socket.onclose();
      window.dispatchEvent(new Event('focus'));
    }
    socket.onopen();
    if (enabled) frame({ type: 'ai_tasks', enabled: true, tasks: [], devices: [] });
    frame(metrics);
  });
  connect(true, false);
  expect(screen.getByText('false')).toBeTruthy();
  connect(false, false);
  expect(screen.getByText('false')).toBeTruthy();
  connect(false, true);
  expect(screen.getByText('true')).toBeTruthy();
  // A disable missed while offline means the hub omits the next initial AI frame.
  connect(false, false);
  expect(screen.getByText('false')).toBeTruthy();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).not.toContain('/api/ai-tasks');
});
