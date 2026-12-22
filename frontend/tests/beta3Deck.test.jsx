import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import { PeripheralList } from '../src/Peripherals.jsx';
import { setLocale } from '../src/i18n/messages.js';
import { KeyIcon } from '../src/deckTiles.jsx';
import { SceneEditor } from '../src/DeckEditor.jsx';
import { AppPickerList, useApps } from '../src/deckApps.jsx';
import { useLayoutEffect, useState } from 'react';

const peek = vi.hoisted(() => vi.fn(async () => true));
vi.mock('../src/ScreenshotControl.jsx', () => ({
  default: ({ controlRef }) => {
    controlRef.current = { open: peek };
    return null;
  },
}));

const step = (id) => ({ action: { id, params: {} }, delay_ms: 0 });
const scenes = [
  { id: 'home', title: 'Home', grid: '3x2', tiles: [
    { kind: 'action', title: 'Peek then mute', steps: [step('screenshot'), step('mute')] },
    { kind: 'folder', title: 'Open folder', page: 'folder', steps: [] },
  ] },
  { id: 'work', title: 'Work', grid: '3x2', tiles: [], auto_apps: ['code.exe'] },
  { id: 'folder', title: 'Folder', grid: '3x2', folder: true, tiles: [] },
];
const hub = { device_id: 'hub', name: 'Hub', online: true };
let stream;
let calls;
let active;
let activate;
let layout;
let layoutRevision;
let peripherals;
let activeOffline;

beforeEach(() => {
  setLocale('en-US');
  peek.mockClear();
  calls = [];
  layout = scenes;
  layoutRevision = 1;
  peripherals = () => [battery('Hub mouse')];
  active = { scene: null, generation: 'initial', pending: null };
  activeOffline = false;
  activate = (body) => {
    active = { scene: body.scene, generation: `after-${body.scene}`, pending: null };
    return Response.json({ ...active, results: [] });
  };
  vi.stubGlobal('EventSource', class {
    constructor() { stream = this; this.listeners = {}; }
    addEventListener(event, callback) { this.listeners[event] = callback; }
    close() {}
  });
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() });
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    const path = url.pathname;
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({ path, body, manual: url.searchParams.has('manual') });
    if (path === '/api/deck') {
      if (options.method === 'PUT') {
        layoutRevision += 1;
        active = { ...active, scene: null, generation: 'profile-updated' };
      }
      const device = url.searchParams.get('device') ?? 'hub';
      return Response.json({ device, source: layoutRevision === 1 ? 'hub' : device, revision: layoutRevision, layout: { scenes: layout } });
    }
    if (path === '/api/deck/audio') return Response.json({ available: true, muted: false, percent: 45 });
    if (path === '/api/deck/preview') return Response.json({ device: 'Hub', checked_at: null,
      steps: [{ action: 'screenshot', name: 'Screen Peek', status: 'available', delay_ms: 0 },
        { action: 'mute', name: '静音', status: 'available', delay_ms: 0 }] });
    if (path === '/api/deck/catalog') return Response.json({ actions: [], launchers: [], plugins: [] });
    if (path === '/api/deck/scene/active') {
      if (activeOffline) throw new TypeError('offline');
      return Response.json({ revision: layoutRevision, target: url.searchParams.get('target'), ...active });
    }
    if (path === '/api/deck/scene/activate') return activate(body);
    if (path === '/api/alerts/ambient') return Response.json({ devices: peripherals(), low: ['Hub mouse'] });
    if (path === '/api/peripherals') return Response.json({ devices: peripherals() });
    if (path === '/api/deck/run') {
      if (body.step === 0) return Response.json({ generation: 'tile-grant', results: [{ effect: 'screenshot' }] });
      if (body.generation !== 'tile-grant') return Response.json({ detail: 'stale' }, { status: 409 });
      return Response.json({ generation: 'tile-grant', results: [] });
    }
    return Response.json({});
  }));
});

afterEach(() => vi.useRealTimers());

it('replaces a failed keycap with the launch glyph and retries on a new revision', () => {
  const tile = { icon: 'app:abcdefgh', steps: [] };
  const checkIconRevision = vi.fn();
  const icon = revision => <KeyIcon tile={tile} deviceId="mac" appIcons={{ revision, iconStatus: 'ready', checkIconRevision }} />;
  const { container, rerender } = render(icon('first'));
  fireEvent.error(container.querySelector('img'));
  expect(container.querySelector('img')).toBeNull();
  expect(container.querySelector('svg')).toBeTruthy();
  expect(checkIconRevision).toHaveBeenCalledOnce();
  rerender(icon('next'));
  expect(new URL(container.querySelector('img').src).searchParams.get('revision')).toBe('next');
});

it('loads icons once the current catalog revision is ready, including after a rescan', async () => {
  const apps = [
    { id: 'abcdefgh', name: 'Studio', running: false },
    { id: 'ijklmnop', name: 'Music', running: false },
  ];
  const checks = new Map();
  fetch.mockImplementation((url, { signal }) => {
    if (url.pathname === '/api/apps') {
      const revision = url.searchParams.has('refresh') ? 'next' : 'initial';
      return Response.json({ apps, revision, icon_status: 'pending' });
    }
    expect(url.pathname).toBe('/api/apps/icons-ready');
    const revision = url.searchParams.get('revision');
    expect(checks.has(revision)).toBe(false);
    return new Promise((resolve) => checks.set(revision, { signal, resolve }));
  });
  function Picker() {
    const inventory = useApps('mac');
    return <AppPickerList target="mac" targetName="Mac" inventory={inventory} onPick={() => {}} onClose={() => {}} />;
  }
  render(<Picker />);
  await screen.findByRole('button', { name: 'Studio' });
  expect(screen.queryAllByRole('img', { hidden: true })).toHaveLength(0);
  await waitFor(() => expect(checks.has('initial')).toBe(true));
  fireEvent.click(screen.getByRole('button', { name: 'Rescan apps' }));
  await waitFor(() => expect(checks.has('next')).toBe(true));
  expect(checks.get('initial').signal.aborted).toBe(true);
  await act(async () => checks.get('initial').resolve(Response.json({ status: 'ready' })));
  expect(document.querySelectorAll('.app-picker-icon img')).toHaveLength(0);
  await act(async () => checks.get('next').resolve(Response.json({ status: 'ready' })));
  const icons = [...document.querySelectorAll('.app-picker-icon img')];
  expect(icons).toHaveLength(2);
  expect(icons.map((img) => new URL(img.src).searchParams.get('revision'))).toEqual(['next', 'next']);
});

it('recovers an icon that fails during the first ready catalog commit', async () => {
  const catalogs = [];
  const checks = [];
  fetch.mockImplementation((url) => {
    if (url.pathname === '/api/apps/icons-ready') {
      checks.push(url.searchParams.get('revision'));
      return Response.json({ status: 'superseded' });
    }
    const revision = catalogs.length ? 'new' : 'initial';
    catalogs.push(revision);
    return Response.json({ apps: [{ id: 'abcdefgh', name: 'Studio' }], revision, icon_status: 'ready' });
  });
  const icon = () => document.querySelector('.app-picker-icon img');
  function Picker() {
    const inventory = useApps('mac');
    useLayoutEffect(() => {
      if (inventory.revision === 'initial') icon().dispatchEvent(new Event('error'));
    }, [inventory.revision]);
    return <AppPickerList target="mac" targetName="Mac" inventory={inventory} onPick={() => {}} onClose={() => {}} />;
  }
  render(<Picker />);
  await waitFor(() => expect(new URL(icon().src).searchParams.get('revision')).toBe('new'));
  expect(checks).toEqual(['initial']);
  expect(catalogs).toEqual(['initial', 'new']);
});

it('recovers lazy icons with one catalog reload per superseded revision', async () => {
  const apps = [
    { id: 'abcdefgh', name: 'Studio' },
    { id: 'ijklmnop', name: 'Music' },
    { id: 'qrstuvwx', name: 'Notes' },
  ];
  let revision = 'initial';
  const catalogs = [];
  const checks = [];
  fetch.mockImplementation(async (url) => {
    if (url.pathname === '/api/apps/icons-ready') {
      const checked = url.searchParams.get('revision');
      checks.push(checked);
      return Response.json({ status: checked === revision ? 'ready' : 'superseded' });
    }
    expect(url.pathname).toBe('/api/apps');
    expect(url.searchParams.has('refresh')).toBe(false);
    catalogs.push(revision);
    return Response.json({ apps, revision, icon_status: 'ready' });
  });
  function Picker() {
    const inventory = useApps('mac');
    return <AppPickerList target="mac" targetName="Mac" inventory={inventory} onPick={() => {}} onClose={() => {}} />;
  }
  const icons = () => [...document.querySelectorAll('.app-picker-icon img')];
  render(<Picker />);
  await waitFor(() => expect(icons()).toHaveLength(3));
  await act(async () => fireEvent.error(icons()[0]));
  expect(catalogs).toEqual(['initial']);
  await waitFor(() => expect(icons()).toHaveLength(2));
  const oldIcons = icons();
  revision = 'new'; // Another picker refreshed before the browser loaded these images.
  await act(async () => oldIcons.forEach((image) => fireEvent.error(image)));
  const revisions = () => icons().map((image) => new URL(image.src).searchParams.get('revision'));
  await waitFor(() => expect(revisions()).toEqual(['new', 'new', 'new']));
  expect(catalogs).toEqual(['initial', 'new']);
  expect(checks).toEqual(['initial', 'initial']);

  revision = 'later';
  await act(async () => icons().forEach((image) => fireEvent.error(image)));
  await waitFor(() => expect(revisions()).toEqual(['later', 'later', 'later']));
  expect(catalogs).toEqual(['initial', 'new', 'later']);
  expect(checks).toEqual(['initial', 'initial', 'new']);
});

it('checks once more when icons fail while an older readiness response is in flight', async () => {
  const apps = [
    { id: 'abcdefgh', name: 'Studio' },
    { id: 'ijklmnop', name: 'Music' },
    { id: 'qrstuvwx', name: 'Notes' },
  ];
  const catalogs = [];
  const checks = [];
  let revision = 'initial';
  let deliverReady;
  fetch.mockImplementation((url) => {
    if (url.pathname === '/api/apps') {
      catalogs.push(revision);
      return Response.json({ apps, revision, icon_status: 'ready' });
    }
    expect(url.pathname).toBe('/api/apps/icons-ready');
    const checked = url.searchParams.get('revision');
    checks.push(checked);
    const response = Response.json({ status: checked === revision ? 'ready' : 'superseded' });
    if (checks.length === 1) return new Promise((resolve) => { deliverReady = () => resolve(response); });
    return response;
  });
  function Picker() {
    const inventory = useApps('mac');
    return <AppPickerList target="mac" targetName="Mac" inventory={inventory} onPick={() => {}} onClose={() => {}} />;
  }
  const icons = () => [...document.querySelectorAll('.app-picker-icon img')];
  render(<Picker />);
  await waitFor(() => expect(icons()).toHaveLength(3));
  fireEvent.error(icons()[0]);
  revision = 'new';
  icons().forEach((icon) => fireEvent.error(icon));
  expect(checks).toEqual(['initial']);
  await act(async () => deliverReady());
  await waitFor(() => expect(icons().map((icon) => new URL(icon.src).searchParams.get('revision'))).toEqual(['new', 'new', 'new']));
  expect(checks).toEqual(['initial', 'initial']);
  expect(catalogs).toEqual(['initial', 'new']);
});

it('preserves a catalog on a failed icon reload and shows the error when returning without a catalog', async () => {
  let macReads = 0;
  const checks = [];
  fetch.mockImplementation((url) => {
    if (url.pathname === '/api/apps/icons-ready') {
      checks.push(url.searchParams.get('revision'));
      return Response.json({ status: 'superseded' });
    }
    expect(url.pathname).toBe('/api/apps');
    if (url.searchParams.get('target') === 'hub') {
      return Response.json({ apps: [{ id: 'ijklmnop', name: 'Notes' }], revision: 'hub' });
    }
    if (++macReads === 1) return Response.json({ apps: [{ id: 'abcdefgh', name: 'Studio' }], revision: 'initial' });
    return Response.json({ detail: 'Catalog request failed' }, { status: 503 });
  });
  function Picker({ target }) {
    const inventory = useApps(target);
    return <AppPickerList target={target} targetName={target} inventory={inventory} onPick={() => {}} onClose={() => {}} />;
  }
  const { rerender } = render(<Picker target="mac" />);
  await screen.findByRole('button', { name: 'Studio' });
  await act(async () => fireEvent.error(document.querySelector('.app-picker-icon img')));
  await waitFor(() => expect(macReads).toBe(2));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Rescan apps' }).disabled).toBe(false));
  expect(screen.getByRole('button', { name: 'Studio' })).toBeTruthy();
  expect(screen.queryByRole('alert')).toBeNull();
  rerender(<Picker target="hub" />);
  await screen.findByRole('button', { name: 'Notes' });
  await act(async () => rerender(<Picker target="mac" />));
  expect((await screen.findByRole('alert')).textContent).toBe('Catalog request failed');
  expect(macReads).toBe(3);
  expect(checks).toEqual(['initial']);
  expect(fetch).toHaveBeenCalledTimes(5);
});

function renderDeck(props) {
  return render(<DeckPage hub={hub} devices={[]} defaultDevice="hub" focus={{}} refreshDevices={() => {}} close={() => {}} {...props} />);
}

const actions = (suffix) => calls.filter(({ path }) => path === `/api/deck/${suffix}`).map(({ body }) => body);

it.each(['context', 'touch'])('opens the macro preview on %s without executing the release click', async (gesture) => {
  renderDeck();
  const key = await screen.findByRole('button', { name: 'Peek then mute' });
  if (gesture === 'context') fireEvent.contextMenu(key);
  else {
    vi.useFakeTimers();
    const down = Object.assign(new Event('pointerdown', { bubbles: true }), { pointerType: 'touch', isPrimary: true, pointerId: 1 });
    fireEvent(key, down);
    await act(async () => vi.advanceTimersByTimeAsync(449));
    expect(actions('preview')).toHaveLength(0);
    await act(async () => vi.advanceTimersByTimeAsync(1));
    fireEvent.pointerUp(key);
    fireEvent.click(key, { detail: 1 });
    vi.useRealTimers();
  }
  const dialog = within(await screen.findByRole('dialog', { name: 'Preview' }));
  await dialog.findByText('2. Mute');
  expect(actions('run')).toHaveLength(0);
  const run = dialog.getByRole('button', { name: 'Run' });
  expect(run.disabled).toBe(false);
  fireEvent.click(run);
  await waitFor(() => expect(actions('run')).toHaveLength(2));
});

it.each(['context menu', 'long press'])('accepts the first folder click after closing a %s preview', async (gesture) => {
  renderDeck();
  const key = await screen.findByRole('button', { name: 'Peek then mute' });
  if (gesture === 'context menu') fireEvent.contextMenu(key, { button: 2 });
  else {
    vi.useFakeTimers();
    fireEvent(key, Object.assign(new Event('pointerdown', { bubbles: true }), { pointerType: 'touch', isPrimary: true, pointerId: 2 }));
    await act(async () => vi.advanceTimersByTimeAsync(450));
    // Some touch browsers omit the compatibility click after a long press.
    fireEvent.pointerUp(key);
    vi.useRealTimers();
  }
  const dialog = within(await screen.findByRole('dialog', { name: 'Preview' }));
  fireEvent.click(dialog.getByText('Close'));
  const folder = screen.getByRole('button', { name: 'Open folder' });
  fireEvent.pointerDown(folder);
  fireEvent.pointerUp(folder);
  fireEvent.click(folder, { detail: 1 });
  await waitFor(() => expect(actions('scene/activate').at(-1)?.scene).toBe('folder'));
  expect(actions('run')).toHaveLength(0);
});

it('allows ambient mode again after a revision invalidates the preview', async () => {
  vi.useFakeTimers();
  await act(async () => renderDeck({ ambientMinutes: 2 }));
  await act(async () => fireEvent.contextMenu(screen.getByRole('button', { name: 'Peek then mute' })));
  expect(screen.getByRole('dialog', { name: 'Preview' })).toBeTruthy();
  layoutRevision++;
  await act(async () => stream.onmessage({ data: String(layoutRevision) }));
  await act(async () => vi.advanceTimersByTimeAsync(120_000));
  expect(screen.queryByRole('dialog', { name: 'Preview' })).toBeNull();
  expect(screen.getByRole('region', { name: 'Ambient mode' })).toBeTruthy();
});

it.each(['scene', 'target'])('forgets the old preview when its %s goes away and returns', async (change) => {
  const studio = { device_id: 'studio', os: 'macos', name: 'Studio', online: true };
  const props = { hub, devices: [studio], defaultDevice: 'studio', focus: {}, close: () => {} };
  const view = renderDeck(props);
  const foreground = (app) => stream.listeners.foreground({ data: JSON.stringify({ device: 'studio', foreground_app: { app } }) });
  fireEvent.contextMenu(await screen.findByRole('button', { name: 'Peek then mute' }));
  await screen.findByRole('dialog', { name: 'Preview' });
  if (change === 'scene') {
    await act(async () => foreground('shell.exe'));
    await act(async () => foreground('code.exe'));
    await screen.findByRole('button', { name: 'Work', pressed: true });
  } else {
    await act(async () => view.rerender(<DeckPage {...props} devices={[{ ...studio, online: false }]} />));
  }
  await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Preview' })).toBeNull());
  if (change === 'scene') await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Home' })));
  else await act(async () => view.rerender(<DeckPage {...props} />));
  await screen.findByRole('button', { name: 'Peek then mute' });
  expect(screen.queryByRole('dialog', { name: 'Preview' })).toBeNull();
  expect(actions('preview')).toHaveLength(1);
});

it('opens with the hub-confirmed scene without running its enter actions', async () => {
  active = { scene: 'work', generation: 'already-active', pending: null };
  renderDeck();
  expect(screen.queryByRole('button', { name: 'Home', pressed: true })).toBeNull();
  await screen.findByRole('button', { name: 'Work', pressed: true });
  expect(actions('scene/active')).toEqual([null]);
  expect(actions('scene/activate')).toEqual([]);
});

it('keeps Deck read-only after a mismatched active scene revision and allows a retry', async () => {
  active = { scene: 'work', revision: 0, generation: 'old' };
  renderDeck();
  const retry = await screen.findByRole('button', { name: 'Could not confirm the active scene. Retry' });
  expect(screen.queryByRole('button', { name: 'Home', pressed: true })).toBeNull();
  expect(actions('scene/activate')).toEqual([]);
  active = { scene: 'work', revision: 1, generation: 'current' };
  fireEvent.click(retry);
  expect(await screen.findByRole('button', { name: 'Work', pressed: true })).toBeTruthy();
});
const reads = (endpoint) => calls.filter(({ path }) => path === endpoint).length;
const battery = (name, age = 0, connected = true) => ({ id: name, name, battery: 9, connected,
  last_seen: new Date(Date.now() - age).toISOString() });

it('activates the displayed single page only on a deliberate tap and allows a rate-limited tap to be retried', async () => {
  layout = [scenes[0]];
  const complete = activate;
  activate = () => {
    activate = complete;
    return Response.json({ detail: 'rate limited' }, { status: 429 });
  };
  renderDeck();
  const home = await screen.findByRole('button', { name: 'Home', pressed: true });
  expect(actions('scene/activate')).toHaveLength(0);
  await act(async () => fireEvent.click(home));
  await act(async () => fireEvent.click(home));
  await act(async () => fireEvent.click(home));
  expect(actions('scene/activate').map(({ scene }) => scene)).toEqual(['home', 'home']);
});

it('continues a Screen Peek → mute macro with the previous step generation', async () => {
  renderDeck();
  const key = await screen.findByRole('button', { name: 'Peek then mute' });
  expect(key.disabled).toBe(false);
  fireEvent.pointerDown(key);
  fireEvent.pointerUp(key);
  fireEvent.click(key, { detail: 1 });
  expect(actions('run')).toHaveLength(1);
  expect(actions('preview')).toHaveLength(0);
  await screen.findByText('Action complete');
  expect(peek).toHaveBeenCalledTimes(1);
  expect(actions('run')).toEqual([
    { scene: 'home', slot: 0, target: 'hub', revision: 1, step: 0, generation: 'initial' },
    { scene: 'home', slot: 0, target: 'hub', revision: 1, step: 1, generation: 'tile-grant' },
  ]);
});

it('reads on load and reconnect and activates on folder navigation and real foreground changes', async () => {
  renderDeck();
  const folder = await screen.findByRole('button', { name: 'Open folder' });
  const foreground = (app) => stream.listeners.foreground({ data: JSON.stringify({ device: 'hub', foreground_app: { app, name: app } }) });
  await act(async () => { stream.onopen(); foreground('shell.exe'); });
  expect(actions('scene/active').length).toBeGreaterThan(0);
  expect(actions('scene/activate')).toEqual([]);
  await act(async () => fireEvent.click(folder));
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Back' })));
  await act(async () => foreground('code.exe'));
  expect(actions('scene/activate')).toEqual([
    { scene: 'folder', target: 'hub', revision: 1, expected_generation: 'initial' },
    { scene: 'home', target: 'hub', revision: 1, expected_generation: 'after-folder' },
    { scene: 'work', target: 'hub', revision: 1, expected_generation: 'after-home' },
  ]);
  expect(calls.filter(({ path }) => path.endsWith('/activate')).map(call => call.manual)).toEqual([true, true, false]);
  await act(async () => { stream.onopen(); foreground('shell.exe'); });
  expect(actions('scene/activate')).toHaveLength(3);
});

it('keeps a sleeping peripheral battery visible and suppresses alert styling', () => {
  render(<PeripheralList compact devices={[{ id: '1', name: 'Mouse', kind: 'mouse', battery: 8,
    asleep: true, updated_at: new Date(Date.now() - 12 * 60_000).toISOString() }]} />);
  const row = screen.getByRole('listitem');
  expect(within(row).getByText('Sleeping · 12 minutes ago')).toBeTruthy();
  expect(within(row).getByText('8%')).toBeTruthy();
  expect(row.hasAttribute('data-tone')).toBe(false);
});

it('reconciles the latest tap after a delayed scene entry', async () => {
  active.scene = 'home';
  const complete = activate;
  let finish;
  activate = body => new Promise(resolve => {
    finish = () => { activate = complete; resolve(complete(body)); };
  });
  renderDeck();
  fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  fireEvent.click(screen.getByRole('button', { name: 'Home' }));
  await act(async () => finish());
  expect(actions('scene/activate').map(body => [body.scene, body.expected_generation])).toEqual([
    ['work', 'initial'], ['home', 'after-work'],
  ]);
});

it('waits for a pending scene observed on the first read before enabling keys', async () => {
  active = { scene: 'home', generation: 'initial', pending: { scene: 'work' } };
  vi.useFakeTimers();
  await act(async () => renderDeck());
  expect(screen.queryByRole('button', { name: 'Peek then mute' })).toBeNull();
  active = { scene: 'work', generation: 'settled', pending: null };
  await act(async () => vi.advanceTimersByTimeAsync(510));
  expect(screen.getByRole('button', { name: 'Work', pressed: true })).toBeTruthy();
  expect(actions('run')).toHaveLength(0);
});

it.each([false, true])('reads back a committed scene before processing the queued tap (offline %s)', async offline => {
  active.scene = 'home';
  const complete = activate;
  let finish;
  activate = body => new Promise((_, reject) => {
    finish = () => { activate = complete; complete(body); activeOffline = offline; reject(new TypeError('lost reply')); };
  });
  renderDeck();
  fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
  stream.onopen();
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  fireEvent.click(screen.getByRole('button', { name: 'Home' }));
  await act(async () => finish());
  if (offline) {
    expect(actions('scene/activate')).toHaveLength(1);
    activeOffline = false;
    await act(async () => stream.onopen());
  }
  expect(actions('scene/activate').map(body => [body.scene, body.expected_generation])).toEqual([
    ['work', 'initial'], ['home', 'after-work'],
  ]);
});

it('loads the renumbered layout when a live revision hits the safe-integer ceiling', async () => {
  layoutRevision = Number.MAX_SAFE_INTEGER;
  renderDeck();
  await screen.findByRole('button', { name: 'Work' });
  await act(async () => stream.onmessage({ data: String(layoutRevision) }));
  layout = [{ ...scenes[0], title: 'Restored Home' }];
  layoutRevision = 1;
  await act(async () => stream.onmessage({ data: '1' }));
  expect(await screen.findByRole('button', { name: 'Restored Home' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Work' })).toBeNull();
});

it('drops a queued manual selection when the layout changes after the tap', async () => {
  active.scene = 'home';
  const complete = activate;
  let finish;
  activate = body => new Promise(resolve => { finish = () => resolve(complete(body)); });
  renderDeck();
  fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  fireEvent.click(screen.getByRole('button', { name: 'Home' }));
  layoutRevision = 2;
  await act(async () => stream.onmessage({ data: '2' }));
  vi.useFakeTimers();
  await act(async () => finish());
  await act(async () => vi.advanceTimersByTimeAsync(1000));
  expect(actions('scene/activate').map(body => [body.scene, body.revision])).toEqual([['work', 1]]);
  expect(screen.getByRole('button', { name: 'Work', pressed: true })).toBeTruthy();
});

it.each([['en-US', 'Skipped Open Playlist when entering the scene.'], ['zh-CN', '场景进入时已跳过打开歌单']])(
  'shows a skipped playlist step alongside successful scene effects in %s', async (locale, message) => {
    setLocale(locale);
    activate = body => Response.json({ ...active, scene: body.scene, generation: 'done',
      results: [{ status: 'skipped', detail: '场景进入时已跳过打开歌单' }, { effect: 'opened' }] });
    renderDeck();
    fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Work', pressed: true })).toBeTruthy();
  });

it.each([['en-US', /did not match/], ['zh-CN', /设备状态与请求的设置不一致/]])(
  'localizes scene readback errors in %s', async (locale, expected) => {
    setLocale(locale);
    activate = body => Response.json({ ...active, scene: body.scene, generation: 'done',
      results: [], enter_error: { step: 0, detail: 'readback_mismatch' } });
    renderDeck();
    fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
    expect((await screen.findByRole('alert')).textContent).toMatch(expected);
  });

it.each([false, true])('exports compact UTF-8 JSON, including a boundary exponent (%s)', async boundary => {
  if (boundary) {
    layout = structuredClone(scenes);
    const args = { integer: 1e18, amount: 1e20, literal: '1e20', padding: '' };
    layout[1].on_enter = [{ action: { id: 'plugin', params: { plugin_id: 'example', action_id: 'run', args } } }];
    args.padding = 'a'.repeat(256 * 1024 - JSON.stringify({ scenes: layout }).length + 17);
    const serve = fetch.getMockImplementation();
    fetch.mockImplementation(async (url, options) => {
      const response = await serve(url, options);
      if (url.pathname !== '/api/deck') return response;
      return new Response((await response.text()).replace('"amount":100000000000000000000', '"amount":1e20'));
    });
  }
  let blob;
  const create = URL.createObjectURL;
  URL.createObjectURL = value => { blob = value; return 'blob:deck'; };
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  try {
    renderDeck();
    const layouts = await screen.findByRole('button', { name: 'Device Layouts' });
    await waitFor(() => expect(layouts.disabled).toBe(false));
    fireEvent.click(layouts);
    fireEvent.click(await screen.findByRole('button', { name: 'Export JSON' }));
    expect(blob.size).toBe(boundary ? 256 * 1024 : new TextEncoder().encode(JSON.stringify({ scenes: layout })).length);
    const reader = new FileReader();
    const contents = new Promise(resolve => { reader.onload = () => resolve(reader.result); });
    reader.readAsText(blob);
    const text = await contents;
    expect(JSON.parse(text)).toEqual({ scenes: layout });
    if (boundary) expect(text).toContain('"integer":1000000000000000000,"amount":1e20');
  } finally {
    URL.createObjectURL = create;
    click.mockRestore();
  }
});

it('refreshes stale generation without retry and uses the refreshed token on the next navigation', async () => {
  const complete = activate;
  activate = () => {
    active = { ...active, scene: 'home', generation: 'external' };
    activate = complete;
    return Response.json({ detail: 'stale' }, { status: 409 });
  };
  renderDeck();
  const work = await screen.findByRole('button', { name: 'Work' });
  await act(async () => fireEvent.click(work));
  expect(actions('scene/activate')).toHaveLength(1);
  expect(actions('scene/active')).toHaveLength(2);
  expect(screen.getByRole('button', { name: 'Home', pressed: true })).toBeTruthy();
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Work' })));
  expect(actions('scene/activate')[1].expected_generation).toBe('external');
});

it('retries a busy scene once and keeps busy and rate limits silent', async () => {
  renderDeck();
  const work = await screen.findByRole('button', { name: 'Work' });
  vi.useFakeTimers();
  activate = () => Response.json({ detail: '该设备正在执行 Deck 动作' }, { status: 409 });
  await act(async () => fireEvent.click(work));
  await act(async () => vi.advanceTimersByTimeAsync(499));
  expect(actions('scene/activate')).toHaveLength(1);
  await act(async () => vi.advanceTimersByTimeAsync(501));
  expect(actions('scene/activate')).toHaveLength(2);
  expect(screen.queryByRole('alert')).toBeNull();
  activate = (body) => Response.json({ ...active, scene: body.scene, generation: 'retried', results: [] });
  await act(async () => fireEvent.click(work));
  expect(actions('scene/activate').map(({ scene }) => scene)).toEqual(['work', 'work', 'work']);
  activate = () => Response.json({ detail: 'rate limited' }, { status: 429 });
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Home' })));
  expect(actions('scene/activate')).toHaveLength(4);
  expect(screen.queryByRole('alert')).toBeNull();
});

it.each([['en-US', 'Couldn’t restore: Volume'], ['zh-CN', '未能恢复：音量']])('localizes a failed volume restore in %s', async (locale, notice) => {
  setLocale(locale);
  activate = (body) => Response.json({ ...active, scene: body.scene, generation: 'next', results: [],
    restore: [{ field: 'percent', status: 'failed' }] });
  renderDeck();
  fireEvent.click(await screen.findByRole('button', { name: 'Work' }));
  expect(await screen.findByText(notice)).toBeTruthy();
});

it('reads through a pending activation and shows both the entry error and failed restore', async () => {
  renderDeck();
  const work = await screen.findByRole('button', { name: 'Work' });
  vi.useFakeTimers();
  activate = () => {
    active = { ...active, pending: { scene: 'work', command_id: 'receipt' } };
    return Response.json({ status: 'pending', generation: 'initial', command_id: 'receipt' }, { status: 202 });
  };
  await act(async () => fireEvent.click(work));
  await act(async () => vi.advanceTimersByTimeAsync(500));
  expect(screen.queryByRole('alert')).toBeNull();
  active = { scene: 'work', revision: 1, generation: 'finished', pending: null,
    restore: [{ field: 'power', status: 'failed' }], enter_error: { step: 1, detail: '执行期间设备状态已变化' } };
  await act(async () => vi.advanceTimersByTimeAsync(500));
  expect(screen.getByRole('alert').textContent).toBe('Scene entry step 2 failed: The device state changed during the action.');
  expect(screen.getByText('Couldn’t restore: Power mode').classList.contains('muted')).toBe(true);
  expect(actions('scene/activate')).toHaveLength(1);
});

it('keeps tracking a pending scene when another profile advances the layout revision', async () => {
  active.scene = 'home';
  const complete = activate;
  activate = () => {
    active = { ...active, pending: { device: 'hub', scene: 'work', command_id: 'receipt' } };
    activate = complete;
    return Response.json({ device: 'hub', scene: 'work', revision: 1, status: 'pending',
      generation: 'initial', command_id: 'receipt' }, { status: 202 });
  };
  renderDeck();
  const work = await screen.findByRole('button', { name: 'Work' });
  vi.useFakeTimers();
  await act(async () => fireEvent.click(work));
  await act(async () => vi.advanceTimersByTimeAsync(500));

  layoutRevision = 2;
  await act(async () => stream.onmessage({ data: '2' }));
  await act(async () => vi.advanceTimersByTimeAsync(500));

  active = { device: 'hub', scene: 'work', generation: 'finished', pending: null,
    restore: [{ field: 'power', status: 'failed' }] };
  await act(async () => vi.advanceTimersByTimeAsync(500));
  // Under full-suite load the mocked fetches can settle a tick late; wait for the confirmed state.
  await vi.waitFor(() => expect(screen.getByText('Couldn’t restore: Power mode')).toBeTruthy());
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Home' })));
  await vi.waitFor(() => expect(actions('scene/activate').at(-1)).toEqual({
    scene: 'home', target: 'hub', revision: 2, expected_generation: 'finished',
  }));
});

it('shows the playlist migration notice only on the save that removed it', async () => {
  const request = fetch.getMockImplementation();
  fetch.mockImplementation(async (url, options) => {
    const response = await request(url, options);
    if (url.pathname !== '/api/deck' || options.method !== 'PUT' || layoutRevision !== 2) return response;
    return Response.json({ ...await response.json(), playlist_removed: true });
  });
  renderDeck();
  const notice = 'Removed Open Playlist from scene entry actions.';
  for (const migrated of [true, false]) {
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Deck' }));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
    expect(screen.queryAllByText(notice)).toHaveLength(migrated ? 1 : 0);
  }
});

it('keeps scene changes in the editor and saving read-only with respect to activation', async () => {
  renderDeck();
  fireEvent.click(await screen.findByRole('button', { name: 'Edit Deck' }));
  fireEvent.click(screen.getByRole('button', { name: 'Work' }));
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
  expect(actions('scene/activate')).toHaveLength(0);
  expect(calls.find(({ path, body }) => path === '/api/deck' && body)?.body.revision).toBe(1);
});

it.each(['save', 'remote edit'])('refreshes the active scene after a %s clears an inherited profile', async (edit) => {
  layout = [scenes[0]];
  active.scene = 'home';
  const studio = { device_id: 'studio', os: 'macos', name: 'Studio', online: true };
  renderDeck({ devices: [studio], defaultDevice: 'studio' });
  const home = await screen.findByRole('button', { name: 'Home', pressed: true });
  await act(async () => fireEvent.click(home));
  expect(actions('scene/activate')).toEqual([]);
  if (edit === 'save') {
    fireEvent.click(screen.getByRole('button', { name: 'Edit Deck' }));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })));
  } else {
    layoutRevision += 1;
    active = { ...active, scene: null, generation: 'profile-updated' };
    await act(async () => stream.onmessage({ data: '2' }));
  }
  expect(actions('scene/activate')).toEqual([]);
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Home', pressed: true })));
  expect(actions('scene/activate')).toEqual([{ scene: 'home', target: 'studio', revision: 2, expected_generation: 'profile-updated' }]);
});

it('keeps ambient open across a foreground switch and swallows the waking pointer sequence', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-12-03T14:00:10Z'));
  const firstLock = { released: false, release: vi.fn(async () => {}) };
  const secondLock = { released: false, release: vi.fn(async () => {}) };
  const wakeLock = { request: vi.fn().mockResolvedValueOnce(firstLock).mockResolvedValueOnce(secondLock) };
  vi.stubGlobal('navigator', { wakeLock });
  await act(async () => renderDeck({ ambientMinutes: 2, calendar: { timezone: 'UTC', events: [
    { title: 'Afternoon call', start: '2026-12-03T15:00:00Z', end: '2026-12-03T15:30:00Z' },
    { title: 'Tomorrow', start: '2026-12-04T09:00:00Z', end: '2026-12-04T09:30:00Z' },
  ] } }));
  const wakeTarget = screen.getByRole('button', { name: 'Peek then mute' });
  const foreground = (app) => stream.listeners.foreground({ data: JSON.stringify({ device: 'hub', foreground_app: { app, name: app } }) });
  await act(async () => foreground('shell.exe'));
  await act(async () => vi.advanceTimersByTimeAsync(120_000));
  const ambient = screen.getByRole('region', { name: 'Ambient mode' });
  const time = ambient.querySelector('time');
  expect(within(ambient).getByText('15:00 · Afternoon call')).toBeTruthy();
  expect(wakeLock.request).toHaveBeenCalledWith('screen');
  const initialTransform = time.parentElement.style.transform;
  await act(async () => vi.advanceTimersByTimeAsync(50_000));
  expect(time.parentElement.style.transform).not.toBe(initialTransform);
  firstLock.released = true;
  await act(async () => document.dispatchEvent(new Event('visibilitychange')));
  expect(wakeLock.request).toHaveBeenCalledTimes(2);
  await act(async () => foreground('code.exe'));
  expect(screen.getByRole('region', { name: 'Ambient mode' })).toBe(ambient);
  expect(actions('scene/activate').at(-1).scene).toBe('work');
  const home = screen.getByRole('button', { name: 'Home', hidden: true });
  fireEvent.pointerDown(ambient, { pointerId: 1, pointerType: 'touch' });
  fireEvent.pointerUp(ambient, { pointerId: 1, pointerType: 'touch' });
  fireEvent.click(home);
  expect(screen.queryByRole('region', { name: 'Ambient mode' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Work', pressed: true })).toBeTruthy();
  expect(wakeTarget.isConnected).toBe(false);
  expect(actions('run')).toHaveLength(0);
  expect(actions('scene/activate')).toHaveLength(1);
  expect(secondLock.release).toHaveBeenCalledTimes(1);
});

it.each(['hub', 'studio'])('uses at most a one-time peripheral read in ambient mode on %s', async (target) => {
  vi.useFakeTimers();
  layout = [{ ...scenes[0], tiles: [{ kind: 'live', live: 'peripherals', steps: [] }] }];
  const local = { ...hub, capabilities: ['peripherals'] };
  const remote = { device_id: 'studio', name: 'Studio', os: 'macos', online: true,
    snapshot: { capabilities: ['peripherals'], peripherals: [battery('Studio mouse'), battery('Disconnected', 0, false), battery('Stale', 9 * 60_000)] } };
  await act(async () => renderDeck({ hub: local, defaultDevice: target, devices: [remote], ambientMinutes: 2 }));
  expect(calls.filter(({ path }) => path === '/api/peripherals')).toHaveLength(target === 'hub' ? 1 : 0);
  await act(async () => vi.advanceTimersByTimeAsync(120_000));
  const ambient = screen.getByRole('region', { name: 'Ambient mode' });
  expect(within(ambient).getByText(target === 'hub' ? /Hub mouse/ : /Studio mouse/)).toBeTruthy();
  expect(within(ambient).queryByText(/Disconnected|Stale/)).toBeNull();
  await act(async () => vi.advanceTimersByTimeAsync(180_000));
  expect(calls.filter(({ path }) => path === '/api/alerts/ambient')).toHaveLength(target === 'hub' ? 1 : 0);
});

it('uses computed ambient status and updates active alerts on the existing metrics stream', async () => {
  vi.useFakeTimers();
  const props = { hub: { ...hub, capabilities: ['peripherals'] }, ambientMinutes: 2 };
  let view;
  await act(async () => { view = renderDeck({ ...props, sample: { active_alerts: [{ type: 'cpu_temperature', title: 'CPU 温度告警' }] } }); });
  expect(reads('/api/alerts/ambient')).toBe(0);
  await act(async () => vi.advanceTimersByTimeAsync(120_000));
  expect(screen.getByText(/Hub mouse/)).toBeTruthy();
  expect(screen.getByText('CPU temperature alert')).toBeTruthy();
  view.rerender(<DeckPage {...props} devices={[]} defaultDevice="hub" focus={{}} close={() => {}}
    sample={{ active_alerts: [] }} />);
  expect(screen.queryByText('CPU temperature alert')).toBeNull();
  await act(async () => vi.advanceTimersByTimeAsync(7 * 60_000));
  expect(reads('/api/alerts/settings')).toBe(0);
  expect(reads('/api/alerts/ambient')).toBe(1);
  expect(reads('/api/peripherals')).toBe(0);
});

it('edits scene steps, excludes client effects and marks non-restorable actions', () => {
  const catalog = {
    actions: [
      { id: 'mute', name: 'Mute', restorable: true },
      { id: 'hotkey', name: 'Hotkey', restorable: false },
      { id: 'screenshot', name: 'Screen Peek', on_enter_allowed: false },
      { id: 'preset', name: 'Preset', parameters: [{ id: 'preset', name: 'Preset', options: [
        { value: 'desktop_left', label: 'Left desktop' },
        { value: 'region_screenshot', label: 'Screenshot', on_enter_allowed: false },
      ] }] },
      { id: 'launcher', name: 'Launcher', parameters: [{ id: 'id', name: 'Launch item', type: 'launcher' }] },
    ],
    launchers: [{ id: 'app', name: 'Editor', kind: 'app' }, { id: 'link', name: 'Example URL', kind: 'url', on_enter_allowed: false }],
  };
  function Editor() {
    const [scene, set] = useState(scenes[0]);
    return <SceneEditor scene={scene} set={set} target={hub} layout={{ scenes }} catalog={catalog} canAdd canRemove />;
  }
  render(<Editor />);
  const details = screen.getByText('When entering the scene').closest('details');
  details.open = true;
  const section = within(details);
  fireEvent.click(section.getByRole('button', { name: 'Add Step' }));
  const action = section.getByRole('combobox', { name: 'Action' });
  expect(within(action).queryByRole('option', { name: 'Screen Peek' })).toBeNull();
  fireEvent.change(action, { target: { value: 'preset' } });
  expect(section.getByRole('option', { name: 'Left desktop' })).toBeTruthy();
  expect(section.queryByRole('option', { name: 'Screenshot Area' })).toBeNull();
  fireEvent.change(action, { target: { value: 'launcher' } });
  expect(section.getByRole('option', { name: 'Editor' })).toBeTruthy();
  expect(section.queryByRole('option', { name: 'Example URL' })).toBeNull();
  fireEvent.change(action, { target: { value: 'hotkey' } });
  expect(section.getByText('Won’t restore')).toBeTruthy();
  const restore = section.getByRole('switch', { name: 'Restore on scene exit' });
  fireEvent.click(restore);
  expect(restore.checked).toBe(true);
  fireEvent.click(section.getByRole('button', { name: 'Delete Step' }));
  expect(section.queryByRole('combobox', { name: 'Action' })).toBeNull();
});
