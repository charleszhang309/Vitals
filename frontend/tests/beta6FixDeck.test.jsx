import { readFileSync } from 'node:fs';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import postcss from 'postcss';
import { beforeEach, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import { setLocale } from '../src/i18n/messages.js';
import { useFocusTimer } from '../src/useFocusTimer.js';

const step = (id, params = {}) => ({ action: { id, params }, delay_ms: 0 });
const focusStep = action => step('focus', { action, minutes: 25 });
const timer = (state, revision) => ({ state, revision, duration_s: 1500, remaining_s: 1500, label: null });
const mac = (devices = ['speaker', 'headphones'], permissions = { post_event: true }) => ({
  device_id: 'mac', name: 'Studio', os: 'macos', online: true,
  snapshot: { permissions, capabilities: ['scene_control_v2'], volume_checked_at: new Date().toISOString(),
    volume: { devices: devices.map(id => ({ id, name: id })), percent: 50, muted: false } },
});

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function serve(steps) {
  const tile = { title: 'Test macro', kind: 'action', color: 'slate', steps };
  const scene = { id: 'main', title: 'Home', grid: '3x2', tiles: [tile] };
  const api = {
    scenes: [scene],
    put: vi.fn(),
    launchers: [],
    run: vi.fn(({ step: index = 0 }) => {
      const { id, params } = steps[index].action;
      return { generation: 'grant', results: id === 'focus' ? [{ effect: 'focus', ...params }] : [] };
    }),
    preview: vi.fn(() => ({ device: 'Studio', steps: steps.map(({ action }) => ({
      action: action.id, name: action.id, status: 'available', delay_ms: 0,
    })) })),
  };
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    const body = options.body && JSON.parse(options.body);
    switch (url.pathname) {
      case '/api/deck': return Response.json({ revision: 1, device: 'mac', layout: { scenes: api.scenes } });
      case '/api/deck/scene/activate': return Response.json({ ...body, generation: 'next', results: [] });
      case '/api/deck/scene/active': return Response.json({ target: 'mac', revision: 1, scene: 'main', generation: 'initial' });
      case '/api/deck/catalog': return Response.json({ actions: [], launchers: api.launchers, plugins: [] });
      case '/api/deck/run': return Response.json(await api.run(body));
      case '/api/deck/preview': return Response.json(await api.preview());
      case '/api/focus/timer': return options.method === 'PUT' ? api.put(body) : Response.json(timer('idle', 0));
      default: return Response.json({});
    }
  }));
  return api;
}

function Deck({ device = mac(), connection = 'online' }) {
  const focus = useFocusTimer(connection);
  return <DeckPage hub={{ device_id: 'hub', name: 'Hub' }} devices={[device]} defaultDevice="mac"
    focus={focus} refreshDevices={() => {}} close={() => {}} />;
}

const key = () => screen.findByRole('button', { name: /Test macro/ });
async function openPreview() {
  fireEvent.contextMenu(await key());
  const dialog = within(await screen.findByRole('dialog', { name: 'Preview' }));
  await dialog.findByText('Studio');
  return dialog.getByRole('button', { name: 'Run' });
}

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('EventSource', class { close() {} });
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() });
});

it('waits for Start and Pause confirmations and uses the revision confirmed by Start', async () => {
  const api = serve([focusStep('start'), focusStep('pause'), step('media')]);
  const start = deferred();
  const pause = deferred();
  api.put.mockReturnValueOnce(start.promise).mockReturnValueOnce(pause.promise);
  render(<Deck />);
  fireEvent.click(await key());
  await waitFor(() => expect(api.put).toHaveBeenCalledWith(expect.objectContaining({ action: 'start', revision: 0 })));
  expect(api.run).toHaveBeenCalledTimes(1);
  await act(async () => start.resolve(Response.json(timer('running', 7))));
  await waitFor(() => expect(api.put).toHaveBeenCalledWith(expect.objectContaining({ action: 'pause', revision: 7 })));
  expect(api.run).toHaveBeenCalledTimes(2);
  expect(screen.queryByText('Action complete')).toBeNull();
  await act(async () => pause.resolve(Response.json(timer('paused', 8))));
  await screen.findByText('Action complete');
  expect(api.run.mock.calls.map(([body]) => [body.step, body.generation])).toEqual([
    [0, 'initial'], [1, 'grant'], [2, 'grant'],
  ]);
});

it('reports a rejected timer mutation and stops before another action', async () => {
  const api = serve([focusStep('start'), step('media')]);
  api.put.mockResolvedValue(Response.json({ detail: 'Timer conflict' }, { status: 409 }));
  render(<Deck />);
  fireEvent.click(await openPreview());
  expect((await screen.findByRole('alert')).textContent).toBe('Timer conflict');
  expect(api.run).toHaveBeenCalledTimes(1);
  expect(screen.queryByText('Action complete')).toBeNull();
});

it('hides an idle Mac reading until the first live audio sample even after the opening deadline', async () => {
  vi.useFakeTimers();
  try {
    const api = serve([step('mute'), step('volume', { step: 10 })]);
    const cached = mac();
    cached.snapshot.audio_refresh_pending = true;
    cached.snapshot.volume.muted = true;
    const page = devices => <DeckPage hub={{ device_id: 'hub', name: 'Hub' }} defaultDevice="mac"
      devices={devices} focus={{}} close={() => {}} refreshDevices={() => {}} />;
    const view = render(page([]));
    await act(async () => vi.advanceTimersByTime(4000));
    await act(async () => view.rerender(page([cached])));
    const button = screen.getByRole('button', { name: 'Test macro' });
    const speaker = within(screen.getByRole('group', { name: 'Speaker' }));
    expect(speaker.getByText('Updating')).toBeTruthy();
    expect(speaker.queryByText('50%')).toBeNull();
    expect(speaker.getByRole('slider').disabled).toBe(true);
    expect(button.disabled).toBe(true);
    await act(async () => fireEvent.contextMenu(button));
    const run = () => within(screen.getByRole('dialog')).getByRole('button', { name: 'Run' });
    expect(run().disabled).toBe(true);
    fireEvent.click(run());
    expect(api.run).not.toHaveBeenCalled();
    const fresh = mac();
    fresh.snapshot.volume.percent = 12;
    await act(async () => view.rerender(page([fresh])));
    expect(speaker.getByText('12%')).toBeTruthy();
    expect(speaker.getByRole('slider').disabled).toBe(false);
    expect(button.disabled).toBe(false);
    expect(run().disabled).toBe(false);
  } finally { vi.useRealTimers(); }
});

it('disables an open mixed macro preview and its key immediately when focus sync drops', async () => {
  const api = serve([step('media'), focusStep('start')]);
  const view = render(<Deck />);
  const button = await key();
  const run = await openPreview();
  expect(run.disabled).toBe(false);
  view.rerender(<Deck connection="offline" />);
  expect(button.disabled).toBe(true);
  expect(run.disabled).toBe(true);
  fireEvent.click(run);
  expect(api.run).not.toHaveBeenCalled();
  view.rerender(<Deck />);
  await waitFor(() => expect(run.disabled).toBe(false));
  expect(api.preview).toHaveBeenCalledTimes(1);
});

it.each([
  ['output count', step('audio_cycle'), mac(['speaker'])],
  ['selected device', step('audio_device', { device_id: 'headphones' }), mac(['speaker', 'dock'])],
  ['keyboard permission', step('hotkey'), mac(undefined, { post_event: false })],
  ['keyboard setting', step('text'), mac(undefined, { keyboard_control_enabled: false })],
  ['screen recording', step('screenshot'), mac(undefined, { screen_recording: false })],
])('updates the key and open preview when %s changes, without polling', async (_, action, denied) => {
  const api = serve([action]);
  const oldPlan = { device: 'Studio', steps: [{ action: action.action.id, name: action.action.id, status: 'unavailable' }] };
  api.preview.mockReturnValueOnce(oldPlan);
  const view = render(<Deck device={denied} />);
  const button = await key();
  const run = await openPreview();
  expect(run.disabled).toBe(true);
  expect(button.disabled).toBe(!['hotkey', 'text', 'screenshot'].includes(action.action.id));
  view.rerender(<Deck />);
  await waitFor(() => expect(run.disabled).toBe(false));
  expect(button.disabled).toBe(false);
  view.rerender(<Deck device={mac()} />);
  expect(api.preview).toHaveBeenCalledTimes(2);
  view.rerender(<Deck device={denied} />);
  expect(run.disabled).toBe(true);
  expect(button.disabled).toBe(!['hotkey', 'text', 'screenshot'].includes(action.action.id));
  fireEvent.click(run);
  expect(api.run).not.toHaveBeenCalled();
});

it('makes the Screen Peek permission explanation reachable without taking a screenshot', async () => {
  const api = serve([step('screenshot')]);
  render(<Deck device={mac(undefined, { screen_recording: false })} />);
  const button = await key();
  button.focus();
  expect(document.activeElement).toBe(button);
  expect(button.getAttribute('aria-description')).toMatch(/record the screen/i);
  fireEvent.click(button);
  expect((await screen.findByRole('alert')).textContent).toBe(button.getAttribute('aria-description'));
  expect(api.run).not.toHaveBeenCalled();
});

it('exposes a URL launcher only after the hub accepts the selected generation', async () => {
  const api = serve([step('launcher', { id: 'link' })]);
  api.launchers = [{ id: 'link', kind: 'url' }];
  api.scenes.push({ id: 'work', title: 'Work', grid: '3x2', tiles: [] });
  const pending = deferred();
  api.run.mockReturnValueOnce(pending.promise);
  const open = vi.spyOn(window, 'open').mockImplementation(() => {});
  try {
    render(<Deck />);
    fireEvent.click(await key());
    await waitFor(() => expect(api.run).toHaveBeenCalledWith(expect.objectContaining({ generation: 'initial' })));
    expect(open).not.toHaveBeenCalled();
    expect(document.querySelector('a[href*="/launchers/link/open"]')).toBeNull();
    await act(async () => pending.resolve({ results: [{ effect: 'link', id: 'link' }] }));
    const link = new URL((await screen.findByRole('link', { name: 'Open link' })).href);
    expect(link.pathname).toBe('/api/deck/launchers/link/open');
    expect(link.searchParams.get('generation_token')).toBe('initial');
    fireEvent.click(screen.getByRole('button', { name: 'Work' }));
    await waitFor(() => expect(document.querySelector('a[href*="/launchers/link/open"]')).toBeNull());
  } finally { open.mockRestore(); }
});

it('keeps both accepted links through a later opened effect until the previewed tile is edited', async () => {
  const api = serve(['first', 'second', 'app'].map(id => step('launcher', { id })));
  api.launchers = [{ id: 'first', kind: 'url', name: 'Docs' }, { id: 'second', kind: 'url', name: 'News' },
    { id: 'app', kind: 'app', name: 'Editor' }];
  api.run.mockImplementation(({ step }) => ({ generation: 'grant', results: [
    step === 2 ? { effect: 'opened' } : { effect: 'link', id: api.launchers[step].id },
  ] }));
  render(<Deck />);

  await key();
  fireEvent.click(screen.getByRole('button', { name: 'Edit Deck' }));
  fireEvent.click(await key());
  const editor = within(screen.getByRole('complementary', { name: 'Edit Key' }));
  fireEvent.click(editor.getByRole('button', { name: 'Preview' }));
  const preview = within(await screen.findByRole('dialog', { name: 'Preview' }));
  await preview.findByText('Studio');
  fireEvent.click(preview.getByRole('button', { name: 'Run' }));

  await waitFor(() => expect(api.run).toHaveBeenCalledTimes(3));
  for (const { id, name } of api.launchers.slice(0, 2)) {
    const link = await screen.findByRole('link', { name: `Open link ${name}` });
    const url = new URL(link.href);
    expect(url.pathname).toBe(`/api/deck/launchers/${id}/open`);
    expect(url.searchParams.get('generation_token')).toBe('initial');
    expect(link.rel).toBe('noreferrer');
  }
  fireEvent.change(editor.getByRole('textbox', { name: 'Title' }), { target: { value: 'Renamed launcher' } });
  expect(screen.queryAllByRole('link', { name: /^Open link/ })).toHaveLength(0);
});

it('keeps eight long launcher names in a wrapping, scrollable toast list', async () => {
  const launchers = Array.from({ length: 8 }, (_, index) => ({
    id: `link${index}`, kind: 'url', name: 'W'.repeat(60) + index,
  }));
  const api = serve(launchers.map(({ id }) => step('launcher', { id })));
  api.launchers = launchers;
  api.run.mockImplementation(({ step }) => ({
    generation: 'grant', results: [{ effect: 'link', id: launchers[step].id }],
  }));
  render(<Deck />);
  fireEvent.click(await key());
  const last = await screen.findByRole('link', { name: `Open link ${launchers.at(-1).name}` });
  const list = last.closest('.deck-toast-links');
  expect(within(list).getAllByRole('link').map(link => link.textContent))
    .toEqual(launchers.map(({ name }) => `Open link ${name}`));
  expect(list.classList.contains('flex-wrap')).toBe(true);

  const css = postcss.parse(readFileSync('src/deck.css', 'utf8'));
  function declarations(selector) {
    const values = {};
    css.walkRules(selector, rule => rule.walkDecls(decl => { values[decl.prop] = decl.value; }));
    return values;
  }
  expect(declarations('.deck-toast-line')['max-width']).toBe('100%');
  expect(declarations('.deck-toast-links')).toMatchObject({
    'max-height': 'min(40dvh, 16rem)', 'overflow-y': 'auto', 'min-width': '0',
  });
  expect(declarations('.deck-toast-links a')).toMatchObject({ 'min-width': '0', 'overflow-wrap': 'anywhere' });
});

it('blocks Lock followed by relative volume on an older Mac before dispatch', async () => {
  const api = serve([step('desktop', { action: 'lock' }), step('volume', { step: 10 })]);
  const device = mac();
  device.snapshot.capabilities = [];
  render(<Deck device={device} />);
  fireEvent.click(await key());
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(api.run).not.toHaveBeenCalled();
  expect((await openPreview()).disabled).toBe(true);
});

it('rechecks permission after a native step before dispatching the next one', async () => {
  const api = serve([step('media'), step('hotkey')]);
  const first = deferred();
  api.run.mockReturnValueOnce(first.promise);
  const view = render(<Deck />);
  fireEvent.click(await openPreview());
  await waitFor(() => expect(api.run).toHaveBeenCalledWith(expect.objectContaining({ step: 0 })));
  view.rerender(<Deck device={mac(undefined, { post_event: false })} />);
  await act(async () => first.resolve({ generation: 'grant', results: [] }));
  expect((await screen.findByRole('alert')).textContent).toMatch(/send keystrokes/);
  expect(api.run).toHaveBeenCalledTimes(1);
});

it.each(['', 'x'.repeat(20001), 'copied'])('validates clipboard on the lock confirmation gesture', async (text) => {
  const api = serve([step('desktop', { action: 'lock' }), step('clipboard')]);
  const readText = vi.fn(async () => text);
  vi.stubGlobal('navigator', { clipboard: { readText } });
  render(<Deck />);
  fireEvent.click(await key());
  expect(readText).not.toHaveBeenCalled();
  fireEvent.click(await screen.findByRole('button', { name: 'Confirm Lock' }));
  expect(readText).toHaveBeenCalledOnce();
  if (text === 'copied') {
    await screen.findByText('Action complete');
    expect(api.run.mock.calls.map(([body]) => [body.step, body.clipboard])).toEqual([[0, text], [1, text]]);
  } else {
    await screen.findByRole('alert');
    expect(api.run).not.toHaveBeenCalled();
  }
});

it('checks the whole macro again after an asynchronous clipboard read before dispatching step zero', async () => {
  const api = serve([step('clipboard'), step('audio_cycle')]);
  const clipboard = deferred();
  vi.stubGlobal('navigator', { clipboard: { readText: () => clipboard.promise } });
  const view = render(<Deck />);
  fireEvent.click(await openPreview());
  view.rerender(<Deck device={mac(['speaker'])} />);
  await act(async () => clipboard.resolve('example'));
  expect((await screen.findByRole('alert')).textContent).toMatch(/audio device is unavailable/i);
  expect(api.run).not.toHaveBeenCalled();
});

it('rechecks focus before applying a client effect returned by an in-flight Deck request', async () => {
  const api = serve([focusStep('start'), step('media')]);
  const first = deferred();
  api.run.mockReturnValueOnce(first.promise);
  const view = render(<Deck />);
  fireEvent.click(await key());
  await waitFor(() => expect(api.run).toHaveBeenCalledTimes(1));
  view.rerender(<Deck connection="offline" />);
  await act(async () => first.resolve({ generation: 'grant', results: [{ effect: 'focus', action: 'start', minutes: 25 }] }));
  expect((await screen.findByRole('alert')).textContent).toBe('Not synced');
  expect(api.put).not.toHaveBeenCalled();
  expect(api.run).toHaveBeenCalledTimes(1);
});
