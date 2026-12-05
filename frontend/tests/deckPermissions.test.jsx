import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import { DeckDisplaySettings } from '../src/PreferenceSettings.jsx';
import { MacPermissions } from '../src/RemoteDevice.jsx';
import { setLocale } from '../src/i18n/messages.js';

const tile = (title, id, params = {}) => ({ kind: 'action', title, icon: '', color: 'slate', span: 1,
  steps: [{ action: { id, params }, delay_ms: 0 }] });
const layout = { scenes: [{ id: 'main', title: '主页', grid: '3x2', tiles: [
  tile('Spotlight', 'hotkey', { keys: 'cmd+space' }),
  tile('Show Desktop', 'preset', { preset: 'show_desktop' }),
  tile('Type', 'text', { text: 'hi' }),
  tile('Lock', 'desktop', { action: 'lock' }),
  null, null,
] }] };
const hub = { device_id: 'hub', name: 'Hub', online: true };
const mac = (permissions) => ({ device_id: 'mac', name: 'Studio', os: 'macos', online: true, statusUnknown: false,
  snapshot: { name: 'Studio', ...(permissions === undefined ? {} : { permissions }) } });

class FakeEventSource { close() {} }

function memoryStorage() {
  const values = new Map();
  return { getItem: (key) => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key), clear: () => values.clear() };
}

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('localStorage', memoryStorage());
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    const path = new URL(url).pathname;
    if (path === '/api/deck') return Response.json({ revision: 1, device: 'mac', source: 'mac', layout });
    if (path === '/api/deck/catalog') return Response.json({ actions: [], launchers: [], plugins: [] });
    if (path === '/api/deck/scene/active') return Response.json({ revision: 1, target: 'mac', scene: null, generation: 'initial' });
    return Response.json({});
  }));
});

function renderDeck(device) {
  return render(<DeckPage close={() => {}} hub={hub} devices={[device]} defaultDevice="mac"
    sample={null} focus={{ running: false, remaining: 0 }} refreshDevices={() => {}} />);
}

const notice = /hasn't granted keyboard control yet/;

it('keeps Settings and Deck in sync after local toggles and cross-tab changes', async () => {
  const device = mac({});
  renderDeck(device);
  render(<DeckDisplaySettings devices={[device]} />);
  const deck = screen.getByRole('region', { name: 'Vitals Deck' });
  const zen = screen.getByRole('switch', { name: 'Zen Mode' });
  const pause = screen.getByRole('switch', { name: /Studio/ });
  function otherTab(key, value) {
    localStorage.setItem(key, value);
    act(() => window.dispatchEvent(new StorageEvent('storage', { key, newValue: value })));
  }
  fireEvent.click(await within(deck).findByRole('button', { name: 'Pause automatic switching' }));
  expect(pause.checked).toBe(true);
  otherTab('vitals.deck.pauseAutoSwitch.mac', '0');
  expect(pause.checked).toBe(false);
  expect(within(deck).getByRole('button', { name: 'Pause automatic switching' }).getAttribute('aria-pressed')).toBe('false');
  fireEvent.click(zen);
  expect(deck.dataset.zen).toBe('true');
  otherTab('vitals.deck.zen', '0');
  expect(deck.dataset.zen).toBe('false');
  expect(zen.checked).toBe(false);
  otherTab('vitals.deck.zen', '1');
  expect(deck.dataset.zen).toBe('true');
});

it('shows plugin errors as compact warnings on feedback and variable keys', async () => {
  const cover = `/api/deck/icons/${'a'.repeat(64)}.png`;
  const pluginTiles = [
    { ...tile('Source state', 'desktop', { action: 'lock' }), kind: 'toggle', feedback: { plugin_id: 'obs', feedback_id: 'active' } },
    { kind: 'live', color: 'slate', title: 'Source name', icon: cover, span: 2, steps: [], feedback: { plugin_id: 'obs', variable_id: 'name' } },
  ];
  const pluginLayout = { scenes: [{ ...layout.scenes[0], grid: '6x3', tiles: [...pluginTiles, ...Array(16).fill(null)] }] };
  vi.mocked(fetch).mockImplementation(async (url) => {
    const path = new URL(url).pathname;
    if (path === '/api/deck') return Response.json({ revision: 1, device: 'mac', source: 'mac', layout: pluginLayout });
    if (path === '/api/deck/catalog') return Response.json({ actions: [], launchers: [], plugins: [] });
    if (path === '/api/deck/scene/active') return Response.json({ revision: 1, target: 'mac', scene: null, generation: 'initial' });
    if (path === '/api/deck/feedback') return Response.json({ values: { 0: { error: 'plugin_unavailable' }, 1: { error: 'plugin_error' } } });
    return Response.json({});
  });
  renderDeck(mac({ post_event: true }));
  for (const [title, warning] of [['Source state', 'Plugin unavailable'], ['Source name', 'Plugin error']]) {
    const keycap = (await screen.findByText(title)).closest('.deck-key');
    const label = await within(keycap).findByText(warning);
    expect(label.classList.contains('deck-key-warning')).toBe(true);
    expect(keycap.dataset.warning).toBe('true');
    expect(keycap.title).toContain(warning);
    expect(keycap.dataset.hasCover).toBe(title === 'Source name' ? 'true' : undefined);
    expect(keycap.closest('.deck-slot').dataset.span).toBe(title === 'Source name' ? '2' : '1');
    expect(keycap.textContent).not.toMatch(/plugin_(?:error|unavailable)|\[object Object\]/);
  }
});

describe('Deck keyboard permission status', () => {
  it('marks only keyboard-type keys and shows one notice for a blocked Mac target', async () => {
    renderDeck(mac({ post_event: false, screen_recording: true }));
    await screen.findByRole('button', { name: /Spotlight/ });
    const blocked = document.querySelectorAll('.deck-key-led[data-permission="blocked"]');
    expect(blocked).toHaveLength(3);
    for (const name of ['Spotlight', 'Show Desktop', 'Type']) {
      const key = screen.getByRole('button', { name: new RegExp(name) });
      expect(key.querySelector('[data-permission="blocked"]')).not.toBeNull();
      expect(key.title).toMatch(/hasn't allowed Vitals to send keystrokes/);
      expect(key.disabled).toBe(false);
      expect(key.getAttribute('aria-description')).toMatch(/send keystrokes/);
      key.focus();
      expect(document.activeElement).toBe(key);
      fireEvent.click(key);
      expect(screen.getByRole('alert').textContent).toMatch(/send keystrokes/);
      expect(fetch.mock.calls.some(([url]) => new URL(url).pathname === '/api/deck/run')).toBe(false);
    }
    const lock = screen.getByRole('button', { name: 'Lock' });
    expect(lock.disabled).toBe(false);
    expect(lock.querySelector('[data-permission]')).toBeNull();
    expect(screen.getAllByText(notice)).toHaveLength(1);
  });

  it('shows nothing when permissions are granted or missing', async () => {
    for (const permissions of [{ post_event: true }, undefined]) {
      const view = renderDeck(mac(permissions));
      await screen.findByRole('button', { name: /Spotlight/ });
      expect(document.querySelector('[data-permission="blocked"]')).toBeNull();
      expect(screen.queryByText(notice)).toBeNull();
      view.unmount();
    }
  });

  it('hides the notice in Zen mode but keeps the key dots', async () => {
    localStorage.setItem('vitals.deck.zen', '1');
    renderDeck(mac({ post_event: false }));
    await screen.findByRole('button', { name: /Spotlight/ });
    await waitFor(() => expect(document.querySelectorAll('[data-permission="blocked"]')).toHaveLength(3));
    expect(screen.queryByText(notice)).toBeNull();
  });
});

describe('Control page permission rows', () => {
  it('shows only a missing screen recording grant; granted, unknown and keyboard values stay hidden', () => {
    const view = render(<MacPermissions device={mac({ post_event: false, keyboard_control_enabled: false })} />);
    expect(screen.queryByRole('group', { name: 'System permissions' })).toBeNull();
    view.rerender(<MacPermissions device={mac({ post_event: true, screen_recording: false })} />);
    expect(screen.getByText('Screen recording')).toBeTruthy();
    expect(screen.getByText('Not allowed')).toBeTruthy();
    expect(screen.queryByText('Keystroke permission')).toBeNull();
    view.rerender(<MacPermissions device={mac(undefined)} />);
    expect(screen.queryByRole('group', { name: 'System permissions' })).toBeNull();
    view.rerender(<MacPermissions device={mac({ post_event: true, screen_recording: true })} />);
    expect(screen.queryByRole('group', { name: 'System permissions' })).toBeNull();
  });
});
