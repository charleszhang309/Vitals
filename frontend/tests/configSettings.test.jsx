import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog } from '../src/appearance.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale } from '../src/i18n/messages.js';
import { defaultCardOrder, readOverviewWidgets } from '../src/overviewCards.js';

const setup = '/api/setup/config';
const task = '/api/alerts/task';
const rates = '/api/rates/settings';
const modes = '/api/control/power/modes';
const notifications = '/api/setup/notifications/test';
const json = (body, status = 200) => Response.json(body, { status });

const hostConfig = {
  host: '::', port: 3993, effective_port: 3993, upload_limit_mib: 64,
  lhm: { url: 'http://localhost:8085/data.json', timeout_seconds: 1, fan_mapping: {} }, lhm_fan_sensor_ids: ['/fan/1'],
  fancontrol_exe: null, fancontrol_mode_sensor: false,
  power_modes: { silent: { guid: 'plan-one', fan_profile: null } },
  ai: { model: 'model', base_url: 'https://api.openai.com/v1' }, health: { timezone: 'UTC' },
  weather: { city_name: 'Toronto', latitude: 43, longitude: -79 }, calendar: { sources: [] }, agents: {},
  webhook: { kind: 'json', json_url_configured: true, json_url_host: 'hooks.example', timeout_seconds: 5, has_key: true },
  restart_required: false,
};

const taskConfig = { source: 'auto', high_percent: 70, high_seconds: 300, low_percent: 10, low_seconds: 120 };
const ratesConfig = { base_currency: 'CAD', target_currencies: ['CNY', 'USD'], restart_required: false };
const plans = { plans: [{ guid: 'plan-one', name: 'Eco' }], slots: { silent: 'plan-one', balanced: null, performance: null } };
const form = async (name) => within(await screen.findByRole('form', { name }));
const save = (section) => section.getByRole('button', { name: 'Save' });
const tab = (name) => fireEvent.click(screen.getByRole('tab', { name }));
const change = (input, value) => fireEvent.change(input, { target: { value } });

let writes;

function mockHub(handle = () => undefined, { remote = false, config = hostConfig } = {}) {
  const fetch = vi.fn(async (url, { method = 'GET', body }) => {
    const { pathname } = new URL(url);
    const payload = body ? JSON.parse(body) : null;
    if (method !== 'GET') writes.push([method, pathname, payload]);
    const response = handle(pathname, method, payload);
    if (response) return response;
    if (pathname === setup) return remote ? json({ detail: '主机配置仅允许本机直连访问' }, 403) : json(config);
    if (pathname === task) return json(taskConfig);
    if (pathname === rates) return json(ratesConfig);
    if (pathname === '/api/control/power/plans') return json(plans);
    if (pathname === '/api/alerts/settings') return json({ enabled: {}, push_configured: true, cpu_temperature_c: 90,
      gpu_temperature_c: 90, temperature_seconds: 30, disk_free_gib: 5, peripheral_battery_percent: 10, cooldown_seconds: 1800 });
    return json({});
  });
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

function openSettings(initialCategory) {
  return render(<I18nProvider><AppearanceDialog initialCategory={initialCategory} onClose={() => {}} telemetry={{}}
    appearance={{ preferences: { widgets: readOverviewWidgets(null), cardOrder: defaultCardOrder, cardWidths: {} }, updates: {} }}
    deviceSettings={{ hub: { device_id: 'hub', platform: 'windows', name: 'Hub', online: true },
      devices: [], aliases: {}, defaultDevice: 'hub' }} /></I18nProvider>);
}

beforeEach(() => {
  writes = [];
  setLocale('en-US');
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/'));
});

it('confirms local-only access, saves IPv6 scope alone, and keeps the restart banner across tabs', async () => {
  const invoke = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  mockHub((path, method, payload) => path === setup && method === 'PATCH'
    ? json({ ...hostConfig, ...payload, restart_required: true }) : undefined);
  openSettings('host');
  const network = await form('Network');
  expect(save(network).disabled).toBe(true);
  fireEvent.click(network.getByRole('button', { name: 'This computer only' }));
  let modal = within(screen.getByRole('dialog', { name: 'Allow local access only?' }));
  expect(modal.getByText(/Mac agents will lose access/)).toBeTruthy();
  fireEvent.click(modal.getByRole('button', { name: 'Cancel' }));
  expect(save(network).disabled).toBe(true);

  fireEvent.click(network.getByRole('button', { name: 'This computer only' }));
  modal = within(screen.getByRole('dialog', { name: 'Allow local access only?' }));
  fireEvent.click(modal.getByRole('button', { name: 'Confirm' }));
  expect(writes).toEqual([]);
  fireEvent.click(save(network));
  expect(await network.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', setup, { host: '::1' }]]);
  tab('Scratchpad');
  expect(screen.getByText('Some settings require a Vitals restart.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Restart now' }));
  expect(invoke).toHaveBeenCalledWith('restart_desktop_hub');
});

it('keeps the running port visible and puts the Serve conflict and next steps beside the rejected port', async () => {
  mockHub((path, method) => path === setup && method === 'PATCH' ? json({
    detail: '请先关闭 Tailscale Serve，修改端口并重启 Vitals 后再重新开启。', code: 'tailscale_serve_enabled',
  }, 409) : undefined);
  openSettings('host');
  const network = await form('Network');
  const port = network.getByRole('spinbutton', { name: 'Port' });
  expect(port.getAttribute('min')).toBe('1024');
  expect(network.getByText('1024–65535')).toBeTruthy();
  change(port, '4001');
  expect(network.getByText('Current port: 3993')).toBeTruthy();
  expect(network.getByText('Switches to 4001 after restart')).toBeTruthy();
  fireEvent.click(save(network));
  const error = await network.findByRole('alert');
  expect(error.textContent).toBe('Turn off Tailscale Serve first. Change the port, restart Vitals, then turn Serve back on.');
  expect(port.getAttribute('aria-describedby').split(' ')).toContain(error.id);
  expect(writes).toEqual([['PATCH', setup, { port: 4001 }]]);
  expect(screen.queryByText('Some settings require a Vitals restart.')).toBeNull();
});

it('hides host controls after host access is denied and validates paired task thresholds before writing', async () => {
  const fetch = mockHub((path, method, payload) => path === task && method === 'PATCH'
    ? json({ ...taskConfig, ...payload }) : undefined, { remote: true });
  openSettings('alerts');
  const detection = await form('Task detection');
  expect(screen.queryByRole('tab', { name: 'Host configuration' })).toBeNull();
  expect(screen.queryByRole('form', { name: 'Push notifications' })).toBeNull();
  change(detection.getByRole('spinbutton', { name: 'Low load' }), '80');
  expect(detection.getByRole('alert').textContent).toMatch(/must be below/);
  fireEvent.click(save(detection));
  expect(writes).toEqual([]);
  change(detection.getByRole('spinbutton', { name: 'High load' }), '90');
  fireEvent.click(detection.getByRole('button', { name: 'GPU' }));
  fireEvent.click(save(detection));
  expect(await detection.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', task, { low_percent: 80, high_percent: 90, source: 'gpu' }]]);

  tab('System status');
  expect(screen.queryByRole('form', { name: 'Power and fans' })).toBeNull();
  expect(screen.queryByText('Hardware monitoring')).toBeNull();
  expect(fetch.mock.calls.some(([url]) => url.pathname === '/api/control/power/plans')).toBe(false);
  tab('Scratchpad');
  expect(screen.queryByRole('form', { name: 'Upload limit' })).toBeNull();
  tab('Overview');
  expect((await form('Exchange rates')).getByRole('textbox', { name: 'Base currency' }).value).toBe('CAD');
});

it('saves file limits and accepts a typed LHM sensor ID when the backend has no sensor list', async () => {
  let config = { ...hostConfig, lhm_fan_sensor_ids: [] };
  mockHub((path, method, payload) => {
    if (path !== setup || method !== 'PATCH') return undefined;
    config = { ...config, ...payload, lhm: { ...config.lhm, ...payload.lhm }, restart_required: true };
    return json(config);
  }, { config });
  openSettings('scratchpad');
  const uploads = await form('Upload limit');
  const size = uploads.getByRole('spinbutton', { name: 'Maximum file size' });
  expect(uploads.getByText('1–2048 MiB')).toBeTruthy();
  change(size, '2049');
  fireEvent.click(save(uploads));
  expect(uploads.getByRole('alert').textContent).toMatch(/between 1 and 2048/);
  change(size, '128');
  fireEvent.click(save(uploads));
  expect(await uploads.findByText('Saved')).toBeTruthy();
  tab('System status');
  const hardware = await form('Hardware monitoring');
  fireEvent.click(hardware.getByRole('button', { name: 'Add' }));
  change(hardware.getByRole('textbox', { name: 'Sensor ID' }), '/custom/fan');
  change(hardware.getByRole('combobox', { name: 'Fan role' }), 'pump');
  fireEvent.click(save(hardware));
  expect(await hardware.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', setup, { upload_limit_mib: 128 }],
    ['PATCH', setup, { lhm: { fan_mapping: { '/custom/fan': 'pump' } } }]]);
});

it('maps mode errors to a specific path input and retries only the unsaved part of the section', async () => {
  let rejected = false;
  mockHub((path, method, payload) => {
    if (path === setup && method === 'PATCH') return json({ ...hostConfig, ...payload, restart_required: true });
    if (path !== modes) return undefined;
    if (!rejected) {
      rejected = true;
      return json({ detail: 'custom_modes.stream.fan_profile 指定的文件不存在或无法访问' }, 422);
    }
    return json({ power_modes: { ...hostConfig.power_modes, ...payload.custom_modes }, restart_required: false });
  });
  openSettings('system');
  const power = await form('Power and fans');
  const hardware = await form('Hardware monitoring');
  fireEvent.click(hardware.getByRole('button', { name: 'Add' }));
  expect(hardware.getByRole('combobox', { name: 'Fan sensor' }).value).toBe('/fan/1');
  fireEvent.click(power.getByRole('switch', { name: 'Control by sensor mode' }));
  fireEvent.click(power.getByRole('button', { name: 'Add' }));
  change(power.getByRole('textbox', { name: 'Mode ID' }), 'stream');
  const plan = power.getByRole('combobox', { name: 'Power plan' });
  await within(plan).findByRole('option', { name: 'Eco' });
  change(plan, 'plan-one');
  const profile = power.getByRole('textbox', { name: 'Fan profile path' });
  change(profile, 'C:\\Fans\\missing.json');
  fireEvent.click(save(power));
  const error = await power.findByRole('alert');
  expect(error.textContent).toMatch(/file doesn’t exist/);
  expect(profile.getAttribute('aria-describedby')).toBe(error.id);
  expect(screen.getByText(/You can restart from the tray menu/)).toBeTruthy();
  change(profile, 'C:\\Fans\\stream.json');
  fireEvent.click(save(power));
  expect(await power.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([
    ['PATCH', setup, { fancontrol_mode_sensor: true }],
    ['PUT', modes, { custom_modes: { stream: { guid: 'plan-one', fan_profile: 'C:\\Fans\\missing.json' } } }],
    ['PUT', modes, { custom_modes: { stream: { guid: 'plan-one', fan_profile: 'C:\\Fans\\stream.json' } } }],
  ]);
});

it('masks the configured Webhook URL, tests the saved destination with a cooldown, and clears it explicitly', async () => {
  let tested = false;
  mockHub((path, method, payload) => {
    if (path === setup && method === 'PATCH') return json({ ...hostConfig, webhook: {
      ...hostConfig.webhook, ...payload.webhook, json_url_configured: false, json_url_host: null,
    }, restart_required: true });
    if (path === notifications) {
      if (tested) return json({ ok: true, code: null });
      tested = true;
      return json({ ok: false, code: 'timeout' }, 502);
    }
    return undefined;
  });
  openSettings('alerts');
  const push = await form('Push notifications');
  expect(push.getByText('Configured · hooks.example')).toBeTruthy();
  expect(push.queryByRole('textbox', { name: 'JSON Webhook URL' })).toBeNull();
  fireEvent.click(push.getByRole('button', { name: 'Replace' }));
  expect(push.getByRole('textbox', { name: 'JSON Webhook URL' }).value).toBe('');
  fireEvent.click(push.getByRole('button', { name: 'Cancel' }));

  const test = push.getByRole('button', { name: 'Send test notification' });
  vi.useFakeTimers({ toFake: ['Date', 'setTimeout', 'clearTimeout'] });
  try {
    await act(async () => fireEvent.click(test));
    expect(push.getByRole('alert').textContent).toMatch(/test timed out/);
    act(() => vi.advanceTimersByTime(9999));
    expect(test.disabled).toBe(true);
    act(() => vi.advanceTimersByTime(1));
    expect(test.disabled).toBe(false);
    await act(async () => fireEvent.click(test));
    expect(push.getByText('Test notification sent')).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
  fireEvent.click(push.getByRole('button', { name: 'Clear' }));
  expect(push.getByText('Saving will clear the JSON Webhook URL.')).toBeTruthy();
  fireEvent.click(save(push));
  expect(await push.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['POST', notifications, {}], ['POST', notifications, {}],
    ['PATCH', setup, { webhook: { kind: 'disabled', json_url: null } }]]);
});

it('saves the base and ordered targets from a remote session and attributes provider errors to the base', async () => {
  let rejected = false;
  mockHub((path, method, payload) => {
    if (path !== rates) return undefined;
    if (method === 'GET') return json({ ...ratesConfig, currencies: ['CAD', 'EUR', 'USD', 'CNY'] });
    if (!rejected) {
      rejected = true;
      return json({ detail: '汇率服务不支持所选基准币种' }, 422);
    }
    return json({ ...ratesConfig, ...payload, restart_required: true });
  }, { remote: true });
  openSettings('overview');
  const exchange = await form('Exchange rates');
  const base = exchange.getByRole('combobox', { name: 'Base currency' });
  change(base, 'EUR');
  fireEvent.click(exchange.getByRole('button', { name: 'Move USD up' }));
  change(exchange.getByRole('textbox', { name: 'Target currency code' }), 'JPY');
  fireEvent.click(exchange.getByRole('button', { name: 'Add' }));
  fireEvent.click(exchange.getByRole('button', { name: 'Delete CNY' }));
  fireEvent.click(save(exchange));
  await waitFor(() => expect(base.getAttribute('aria-invalid')).toBe('true'));
  expect(exchange.getByRole('alert').textContent).toMatch(/provider doesn’t support/);
  fireEvent.click(save(exchange));
  expect(await exchange.findByText('Saved')).toBeTruthy();
  expect(writes.at(-1)).toEqual(['PATCH', rates, { base_currency: 'EUR', target_currencies: ['USD', 'JPY'] }]);
  expect(screen.getByText(/You can restart from the tray menu/)).toBeTruthy();
});
