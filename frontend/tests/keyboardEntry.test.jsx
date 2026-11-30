import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const calls = [];
async function load(mode) {
  vi.resetModules();
  window.__VITALS_DESKTOP_PLATFORM__ = 'macos';
  window.__TAURI__ = { core: { invoke: (command, args) => {
    calls.push([command, args]);
    return command === 'get_desktop_mode' ? Promise.resolve(mode) : Promise.resolve(null);
  } } };
  return import('../src/DesktopChrome.jsx');
}

afterEach(() => {
  delete window.__VITALS_DESKTOP_PLATFORM__;
  delete window.__TAURI__;
  calls.length = 0;
});

describe('Deck keyboard control entry', () => {
  it('maps reported permissions to a read-only state', async () => {
    const { keyboardControlState } = await load({ mode: 'hub' });
    expect(keyboardControlState({ keyboard_control_enabled: false, post_event: true })).toBe('off');
    expect(keyboardControlState({ keyboard_control_enabled: true, post_event: true })).toBe('on');
    expect(keyboardControlState({ keyboard_control_enabled: true, post_event: false })).toBe('needs-grant');
    expect(keyboardControlState({})).toBe('unknown');
    expect(keyboardControlState(undefined)).toBe('unknown');
  });

  it('finds this Mac among agents in remote mode and only opens desktop settings', async () => {
    const { KeyboardControlEntry } = await load({ mode: 'remote', device_id: 'mac-1' });
    const devices = [{ device_id: 'mac-1', snapshot: { permissions: { keyboard_control_enabled: true, post_event: false } } }];
    render(<KeyboardControlEntry hub={{ permissions: { keyboard_control_enabled: false } }} devices={devices} />);
    expect(await screen.findByText('On, waiting for macOS permission')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Manage in desktop settings' }));
    await waitFor(() => expect(calls.map(([command]) => command)).toEqual(['get_desktop_mode', 'open_keyboard_settings']));
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('uses the hub report when this Mac is the hub', async () => {
    const { KeyboardControlEntry } = await load({ mode: 'hub' });
    render(<KeyboardControlEntry hub={{ permissions: { keyboard_control_enabled: false } }} devices={[]} />);
    expect(await screen.findByText('Off')).toBeTruthy();
  });
});
