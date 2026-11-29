import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { keyboardBlockReason, reports, supports, targetState } from '../src/controlDevice.js';
import { aiReading, batteryTone, KeyIcon, liveReadings, peripheralLevel } from '../src/deckTiles.jsx';
import { readOverviewWidgets } from '../src/overviewCards.js';
import { setLocale } from '../src/i18n/messages.js';

const hub = (extra = {}) => ({ device_id: 'hub', name: 'Hub', platform: 'windows', ...extra });
const mac = (snapshot = {}) => ({ device_id: 'mac', name: 'Mac', os: 'macos', snapshot });

describe('host capabilities and state', () => {
  it('treats unknown capabilities as supported but not reported', () => {
    expect(supports(hub(), 'brightness')).toBe(true);
    expect(reports(hub(), 'brightness')).toBe(false);
    expect(supports(hub({ capabilities: ['apps'] }), 'brightness')).toBe(false);
    expect(reports(mac({ capabilities: ['brightness'] }), 'brightness')).toBe(true);
  });

  it('reads appearance and DND from the hub or the agent snapshot', () => {
    expect(targetState(hub({ appearance: 'dark', dnd: true }))).toEqual({ appearance: 'dark', dnd: true });
    expect(targetState(mac({ appearance: 'light' }))).toEqual({ appearance: 'light', dnd: null });
  });

  it('warns about a Mac hub that reports keyboard control off', () => {
    expect(keyboardBlockReason(hub({ platform: 'macos', permissions: { keyboard_control_enabled: false } }))).toBe('disabled');
    expect(keyboardBlockReason(hub({ platform: 'windows', permissions: { keyboard_control_enabled: false } }))).toBe(null);
  });
});

describe('live readouts', () => {
  const devices = [
    { id: 'mouse', name: 'Mouse', kind: 'mouse', battery: 64, charging: false },
    { id: 'pods', name: 'AirPods', kind: 'earbuds', battery: null, charging: null,
      parts: { left: { battery: 12 }, right: { battery: 40 }, case: { battery: 5 } } },
  ];

  it('picks the lowest peripheral, ignoring the AirPods case, with red/amber tones', () => {
    setLocale('en-US');
    expect(peripheralLevel(devices[1])).toBe(12);
    const lowest = liveReadings('peripherals', { peripherals: devices });
    expect(lowest).toMatchObject({ name: 'AirPods', load: 12, tone: 'hot' });
    expect(lowest.hint).toBe('L 12% · R 40% · Case 5%');
    expect(liveReadings('peripherals', { peripherals: devices, source: 'mouse' })).toMatchObject({ name: 'Mouse', load: 64, tone: 'cool' });
    expect(batteryTone(20)).toBe('warm');
    expect(liveReadings('peripherals', { peripherals: [] }).hint).toBe('No peripherals');
  });

  it('reads memory and network', () => {
    const sample = { memory: { used_bytes: 8 * 1024 ** 3, total_bytes: 16 * 1024 ** 3 }, network: { download_bytes_per_sec: 1000, upload_bytes_per_sec: 10 } };
    expect(liveReadings('memory', { sample })).toMatchObject({ load: 50 });
    expect(liveReadings('network', { sample })).toEqual({ down: 1000, up: 10 });
  });

  it('selects an AI provider quota, falling back to today\'s tokens', () => {
    const ai = { today: '2026-11-29', sources: [
      { id: 'codex', name: 'Codex', available: true, today_tokens: 10, quota: { five_hour: null, seven_day: { remaining_percent: 70 } } },
      { id: 'claude', name: 'Claude Code', available: true, today_tokens: 2500, quota: { five_hour: { remaining_percent: 40 } } },
      { id: 'deepseek', name: 'DeepSeek', available: true, today_tokens: 900 },
    ] };
    expect(aiReading(ai, 'auto')).toMatchObject({ name: 'Codex', window: 'seven_day', percent: 70 });
    expect(liveReadings('ai', { ai, source: 'claude' })).toMatchObject({ name: 'Claude Code', load: 40 });
    expect(aiReading(ai, 'claude')).toMatchObject({ name: 'Claude Code', window: 'five_hour', percent: 40 });
    expect(aiReading(ai, 'deepseek')).toMatchObject({ name: 'DeepSeek', percent: null, tokens: 900 });
    expect(aiReading(ai, 'openai')).toBe(null);
  });
});

describe('keycaps and overview', () => {
  it('renders a native app icon for app:<id> scoped to the profile device', () => {
    const tile = { kind: 'action', icon: 'app:ef88144d76691d567c8f0c40', steps: [{ action: { id: 'app', params: {} } }] };
    const { container } = render(<KeyIcon tile={tile} state={{}} deviceId="hub" />);
    expect(container.querySelector('img').getAttribute('src')).toContain('/api/apps/icon?target=hub&id=ef88144d76691d567c8f0c40');
  });

  it('keeps the Peripherals card opt-in, also for saved preferences', () => {
    expect(readOverviewWidgets(null).peripherals).toBe(false);
    expect(readOverviewWidgets({ widgets: { weather: true } }).peripherals).toBe(false);
    expect(readOverviewWidgets({ widgets: { peripherals: true } }).peripherals).toBe(true);
    expect(readOverviewWidgets({ widgets: {} }).weather).toBe(true);
  });
});
