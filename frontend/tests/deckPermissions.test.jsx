import { render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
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
    return Response.json({});
  }));
});

function renderDeck(device) {
  return render(<DeckPage close={() => {}} hub={hub} devices={[device]} defaultDevice="mac"
    sample={null} focus={{ running: false, remaining: 0 }} refreshDevices={() => {}} />);
}

const notice = /hasn't granted keyboard control yet/;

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
    }
    expect(screen.getByRole('button', { name: 'Lock' }).querySelector('[data-permission]')).toBeNull();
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
  it('shows reported values, hides unknown rows and gives the hint only when keyboard control is denied', () => {
    const view = render(<MacPermissions device={mac({ post_event: false })} />);
    expect(screen.getByText('Keystroke permission')).toBeTruthy();
    expect(screen.getByText('Not allowed')).toBeTruthy();
    expect(screen.queryByText('Screen recording')).toBeNull();
    expect(screen.getByText(/desktop settings for the permission steps/)).toBeTruthy();
    view.rerender(<MacPermissions device={mac({ post_event: true, screen_recording: false })} />);
    expect(screen.getByText('Allowed')).toBeTruthy();
    expect(screen.getByText('Screen recording')).toBeTruthy();
    expect(screen.queryByText(/permission steps/)).toBeNull();
    view.rerender(<MacPermissions device={mac({ keyboard_control_enabled: false, post_event: true })} />);
    expect(screen.getByText('Deck keyboard control')).toBeTruthy();
    expect(screen.getByText('Off')).toBeTruthy();
    expect(screen.getByText(/turn on "Deck Keyboard Control" in the Vitals menu/)).toBeTruthy();
    view.rerender(<MacPermissions device={mac(undefined)} />);
    expect(screen.queryByRole('group', { name: 'System permissions' })).toBeNull();
  });
});
