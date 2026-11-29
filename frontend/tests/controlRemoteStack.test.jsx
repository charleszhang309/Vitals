import { render } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import ControlPage from '../src/ControlPage.jsx';

vi.mock('../src/api.js', () => ({
  request: () => new Promise(() => {}), postJson: () => new Promise(() => {}), sendJson: () => new Promise(() => {}),
  httpUrl: (path) => new URL(path, 'http://localhost'),
}));

const hub = { device_id: 'hub', name: 'Hub', platform: 'windows', online: true, capabilities: ['peripherals'] };
const mac = (cpu) => ({ device_id: 'mac-1', name: 'MacBook', os: 'macos', online: true, statusUnknown: false, last_seen: cpu, commands: [],
  snapshot: { name: 'MacBook', os: 'macos', cpu: { usage_percent: cpu }, memory: { percent: 40 }, disks: [], top_processes: [], capabilities: ['peripherals'], volume: {} } });
const media = { sessions: [], track: null, current: null, reload: () => {}, select: () => {} };

it('keeps exactly one remote control block while a Mac snapshot keeps updating', () => {
  const props = { hub, devices: [], media, power: { data: null }, onDevice: () => {}, onAgentCommand: () => {}, onAgentActivity: () => {},
    onMonitor: () => {}, open: false, onOpenChange: () => {} };
  const view = render(<ControlPage {...props} device={mac(10)} />);
  for (let cpu = 11; cpu < 16; cpu += 1) view.rerender(<ControlPage {...props} device={mac(cpu)} />);
  expect(view.container.querySelectorAll('.remote-quick')).toHaveLength(1);
  expect(view.container.querySelectorAll('.peripherals-panel')).toHaveLength(1);
});
