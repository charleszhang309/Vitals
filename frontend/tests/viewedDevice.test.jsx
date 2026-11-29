import { renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { viewedDevice, viewedDeviceHeaders } from '../src/controlDevice.js';
import useOverviewResource from '../src/useOverviewResource.js';

const calls = vi.hoisted(() => []);
vi.mock('../src/api.js', () => ({
  request: (path, options) => { calls.push(options.headers); return Promise.resolve({ devices: [] }); },
}));

const mac = { device_id: 'mac-1' };

describe('viewed device signal', () => {
  it('follows Deck, Control, monitor and remote Today cards, otherwise reports hub', () => {
    expect(viewedDevice({ deckOpen: true, deckDevice: 'mac-1', view: 'today' })).toBe('mac-1');
    expect(viewedDevice({ deckOpen: true, deckDevice: null, defaultDevice: 'hub' })).toBe('hub');
    expect(viewedDevice({ view: 'control', device: mac })).toBe('mac-1');
    expect(viewedDevice({ view: 'control', device: null })).toBe('hub');
    expect(viewedDevice({ view: 'scratchpad', monitorOpen: true, device: mac })).toBe('mac-1');
    expect(viewedDevice({ view: 'today', defaultDevice: 'mac-1', primaryDevice: mac, widgets: {} })).toBe('mac-1');
    expect(viewedDevice({ view: 'today', defaultDevice: 'mac-1', primaryDevice: mac, widgets: { host: false, media: false } })).toBe('hub');
    expect(viewedDevice({ view: 'scratchpad', device: mac })).toBe('hub');
    expect(viewedDevice({ clockOpen: true, view: 'control', device: mac })).toBe('hub');
    expect(viewedDevice({ clockOpen: true, deckOpen: true, deckDevice: 'mac-1' })).toBe('hub');
  });

  it('only sends header-safe device IDs', () => {
    expect(viewedDeviceHeaders('mac-1')).toEqual({ 'X-Vitals-Viewed-Device': 'mac-1' });
    expect(viewedDeviceHeaders('我的 Mac')).toBeUndefined();
    expect(viewedDeviceHeaders(null)).toBeUndefined();
  });

  it('sends the header on polls and reloads right away when it changes', async () => {
    calls.length = 0;
    const { rerender } = renderHook(({ headers }) => useOverviewResource('/api/agents', 60_000, true, 0, headers),
      { initialProps: { headers: { 'X-Vitals-Viewed-Device': 'hub' } } });
    await waitFor(() => expect(calls).toEqual([{ 'X-Vitals-Viewed-Device': 'hub' }]));
    rerender({ headers: { 'X-Vitals-Viewed-Device': 'mac-1' } });
    await waitFor(() => expect(calls.at(-1)).toEqual({ 'X-Vitals-Viewed-Device': 'mac-1' }));
    rerender({ headers: { 'X-Vitals-Viewed-Device': 'mac-1' } });
    expect(calls).toHaveLength(2);
  });
});
