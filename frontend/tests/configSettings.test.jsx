import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog } from '../src/appearance.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale, t } from '../src/i18n/messages.js';
import { defaultCardOrder, readOverviewWidgets } from '../src/overviewCards.js';

const setup = '/api/setup/config';
const task = '/api/alerts/task';
const rates = '/api/rates/settings';
const modes = '/api/control/power/modes';
const notifications = '/api/setup/notifications/test';
const powerPlans = '/api/control/power/plans';
const slots = '/api/control/power/slots';
const json = (body, status = 200) => Response.json(body, { status });

const hostConfig = {
  host: '::', port: 3993, effective_port: 3993, upload_limit_mib: 64,
  lhm: { url: 'http://localhost:8085/data.json', timeout_seconds: 1, fan_mapping: {} }, lhm_fan_sensor_ids: ['/fan/1'],
  fancontrol_exe: null, fancontrol_mode_sensor: false,
  power_modes: { silent: { guid: 'plan-one', fan_profile: null } },
  ai: { model: 'model', base_url: 'https://api.openai.com/v1' }, health: { timezone: 'UTC' },
  weather: { city_name: 'Toronto', latitude: 43, longitude: -79 }, calendar: { sources: [] }, agents: {},
  webhook: { kind: 'json', json_url_configured: true, json_url_host: 'hooks.example', timeout_seconds: 5, has_key: true },
  restart_required: false, revision: 'host-1',
};

const taskConfig = { source: 'auto', high_percent: 70, high_seconds: 300, low_percent: 10, low_seconds: 120 };
const ratesConfig = { base_currency: 'CAD', target_currencies: ['CNY', 'USD'], restart_required: false, revision: 'rates-1' };
const plans = { plans: [{ guid: 'plan-one', name: 'Eco' }],
  slots: { silent: 'plan-one', balanced: null, performance: null }, revision: 'slots-1' };
const form = async (name) => within(await screen.findByRole('form', { name }));
const save = (section) => section.getByRole('button', { name: 'Save' });
const tab = (name) => fireEvent.click(screen.getByRole('tab', { name }));
const change = (input, value) => fireEvent.change(input, { target: { value } });

let writes;

function mockHub(handle = () => undefined, { config = hostConfig } = {}) {
  const fetch = vi.fn(async (url, { method = 'GET', body }) => {
    const { pathname } = new URL(url);
    const payload = body ? JSON.parse(body) : null;
    if (method !== 'GET') writes.push([method, pathname, payload]);
    const response = handle(pathname, method, payload);
    if (response) return response;
    if (pathname === setup) return json(config);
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

function openSettings(initialCategory, { hostSession = true, canRestart = false } = {}) {
  return render(<I18nProvider><AppearanceDialog initialCategory={initialCategory} onClose={() => {}} telemetry={{}}
    systemInfo={{ direct_host: true, host_session: hostSession }} canRestart={canRestart}
    appearance={{ preferences: { widgets: readOverviewWidgets(null), cardOrder: defaultCardOrder, cardWidths: {} }, updates: {} }}
    deviceSettings={{ hub: { device_id: 'hub', platform: 'windows', name: 'Hub', online: true },
      devices: [], aliases: {}, defaultDevice: 'hub' }} /></I18nProvider>);
}

beforeEach(() => {
  writes = [];
  setLocale('en-US');
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/'));
});

it.each([
  ['zh-CN', '重启后，仍使用共享令牌的设备需要更新令牌。已使用独立设备令牌配对的设备可继续连接。'],
  ['en-US', 'After restart, update devices that still use the shared token. Devices enrolled with their own token will stay connected.'],
])('explains which devices need the rotated token in %s before any write', async (locale, copy) => {
  setLocale(locale);
  mockHub(undefined, { config: { ...hostConfig, agents: { has_token: true } } });
  openSettings('host');
  fireEvent.click(await screen.findByRole('button', { name: t('重新生成令牌') }));
  expect(screen.getByText(copy)).toBeTruthy();
  expect(screen.getByRole('button', { name: t('确认重新生成') })).toBeTruthy();
  expect(writes).toEqual([]);
});

it.each(['calendar', 'launchers'])('rebases a stale %s rename by ID while retaining an addition', async kind => {
  const calendar = kind === 'calendar';
  const row = calendar ? { id: 'a', name: 'Work', type: 'ics', color: '#123456', writable: false, has_url: true }
    : { id: 'a', name: 'Work', kind: 'url', target: 'https://example.org' };
  const added = { ...row, id: 'b', name: 'Added' };
  const config = rows => ({ ...hostConfig, [kind]: calendar ? { sources: rows } : rows });
  const base = config([row]);
  const fresh = { ...config([row, added]), revision: 'host-2' };
  let concurrent = false;
  mockHub((path, method, body) => {
    if (path !== setup) return;
    if (method === 'GET') return json(concurrent ? fresh : base);
    if (body.revision !== fresh.revision) return json({ code: 'config_changed' }, 409);
    return json({ ...fresh, [kind]: body[kind], revision: 'host-3' });
  });
  openSettings('host');
  const section = within((await screen.findByRole('heading', { name: t(calendar ? '日历源' : '快捷启动') })).closest('form'));
  change(section.getByRole('textbox', { name: t('名称') }), 'My edit');
  concurrent = true;
  fireEvent.click(section.getByRole('button', { name: t(calendar ? '保存日历源' : '保存') }));
  await waitFor(() => expect(writes.length).toBe(2));
  expect(writes.map(([, , body]) => body.revision)).toEqual(['host-1', 'host-2']);
  const list = writes[1][2][kind];
  expect((calendar ? list.sources : list).map(({ id, name }) => [id, name])).toEqual([['a', 'My edit'], ['b', 'Added']]);
});

it('keeps redacted credentials safe when a stale tab removes a calendar', async () => {
  const row = { id: 'a', name: 'Work', type: 'ics', color: '#123456', writable: false, has_url: true };
  const config = { ...hostConfig, calendar: { sources: [row] } };
  mockHub((path, method) => path === setup && method === 'PATCH' ? json({ code: 'config_changed' }, 409) : undefined, { config });
  openSettings('host');
  fireEvent.click(await screen.findByRole('button', { name: t('移除{p1}', { p1: 'Work' }) }));
  fireEvent.click(screen.getByRole('button', { name: t('保存日历源') }));
  expect(await screen.findByText(t('此项已在其他设备上更改，请重新打开设置后再编辑。'))).toBeTruthy();
  expect(writes).toHaveLength(1);
});

it('discards stale custom modes after a conflict and retains the other editor’s addition on retry', async () => {
  const stream = { guid: null, fan_profile: null };
  let current = { ...hostConfig, power_modes: { ...hostConfig.power_modes, stream } };
  mockHub((path, method, payload) => {
    if (path === setup && method === 'GET') return json(current);
    if (path !== modes) return;
    if (payload.revision !== current.revision) return json({ code: 'config_changed' }, 409);
    return json({ power_modes: { ...hostConfig.power_modes, ...payload.custom_modes }, revision: 'host-3' });
  });
  openSettings('system');
  const power = await form('Power and fans');
  change(power.getByDisplayValue('stream'), 'gaming');
  current = { ...current, revision: 'host-2', power_modes: { ...current.power_modes, studio: { ...stream, guid: 'plan-one' } } };
  fireEvent.click(save(power));
  await power.findByText(t('其他设备已修改，已重新载入'));
  expect(power.getByDisplayValue('studio')).toBeTruthy();
  expect(save(power).disabled).toBe(true);
  change(power.getByDisplayValue('stream'), 'gaming');
  fireEvent.click(save(power));
  await power.findByText('Saved');
  expect(writes.at(-1)).toEqual(['PUT', modes, { revision: 'host-2', custom_modes: {
    gaming: stream, studio: current.power_modes.studio,
  } }]);
});

it.each([
  [setup, '无法更新配置文件，请检查文件权限或重新打开设置'],
  [modes, '无法保存电源模式，请检查配置文件后重试'],
])('keeps custom modes for retry after a 409 write failure at %s', async (endpoint, detail) => {
  let failed = false;
  mockHub((path, method, payload) => {
    if (method === 'GET') return;
    if (path === endpoint && !failed) {
      failed = true;
      return json({ detail }, 409);
    }
    if (path === setup) return json({ ...hostConfig, ...payload, revision: 'host-2' });
    if (path === modes) return json({ power_modes: { ...hostConfig.power_modes, ...payload.custom_modes }, revision: 'host-3' });
  });
  openSettings('system');
  const power = await form('Power and fans');
  fireEvent.click(power.getByRole('switch', { name: 'Control by sensor mode' }));
  fireEvent.click(power.getByRole('button', { name: 'Add' }));
  change(power.getByRole('textbox', { name: 'Mode ID' }), 'stream');
  fireEvent.click(save(power));
  expect((await power.findByRole('alert')).textContent).toBe(t(detail));
  expect(power.getByDisplayValue('stream')).toBeTruthy();
  expect(save(power).disabled).toBe(false);
  fireEvent.click(save(power));
  await power.findByText('Saved');
  expect(writes).toHaveLength(3);
  expect(writes.at(-1)).toEqual(['PUT', modes, {
    revision: 'host-2', custom_modes: { stream: { guid: null, fan_profile: null } },
  }]);
});

it('clears only submitted secrets that were not edited during the save', async () => {
  let finish;
  mockHub((path, method) => {
    if (path === setup && method === 'PATCH') return new Promise(resolve => { finish = resolve; });
  });
  openSettings('host');
  const first = await screen.findByLabelText('DeepSeek API Key');
  const second = screen.getByLabelText('OpenAI Admin Key');
  change(first, 'submitted');
  change(second, 'unchanged');
  const section = within(first.form);
  fireEvent.click(save(section));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  change(first, 'next');
  await act(async () => finish(json({ ...hostConfig, ai_usage: { has_deepseek_api_key: true, has_openai_admin_key: true } })));
  expect(section.getByText(t('设置已保存'))).toBeTruthy();
  expect(first.value).toBe('next');
  expect(second.value).toBe('');
});

it('shows an unavailable Tailscale status after the initial error and recovers on refresh', async () => {
  let failed = true;
  mockHub(path => path === '/api/setup/tailscale'
    ? failed ? json({ detail: 'Network unavailable' }, 503) : json({ installed: false }) : undefined);
  openSettings('host');
  await screen.findByText('Tailscale status unavailable');
  expect(screen.getByText('Network unavailable')).toBeTruthy();
  expect(screen.queryByText(t('正在读取状态…'))).toBeNull();
  failed = false;
  fireEvent.click(screen.getByRole('button', { name: t('刷新状态') }));
  await screen.findByText(t('本机未安装 Tailscale'));
  expect(screen.queryByText('Network unavailable')).toBeNull();
});

it('requires a decision before replacing another device’s fan mapping', async () => {
  let current = hostConfig;
  mockHub((path, method) => path === setup ? method === 'GET' ? json(current) : json({ code: 'config_changed' }, 409) : undefined);
  openSettings('system');
  const hardware = await form(t('硬件监控'));
  fireEvent.click(hardware.getByRole('button', { name: t('添加') }));
  current = { ...hostConfig, revision: 'host-2', lhm: { ...hostConfig.lhm, fan_mapping: { '/remote': 'gpu' } } };
  fireEvent.click(save(hardware));
  expect(await hardware.findByText('/remote · gpu')).toBeTruthy();
  expect(save(hardware).disabled).toBe(true);
  fireEvent.click(hardware.getByRole('button', { name: 'Use the other device’s list' }));
  expect(save(hardware).disabled).toBe(true);
  expect(writes).toHaveLength(1);
});

it('keeps an in-flight token generation result in Settings across categories', async () => {
  let respond;
  const health = { ...hostConfig.health, has_ingest_token: false, export_dir: null };
  mockHub((path, method) => {
    if (path === setup && method === 'PATCH') return new Promise((resolve) => { respond = resolve; });
  }, { config: { ...hostConfig, health } });
  openSettings('host');
  let section = await form('Health data');
  fireEvent.click(section.getByRole('button', { name: 'Generate new token' }));
  fireEvent.click(save(section));
  await waitFor(() => expect(respond).toBeTypeOf('function'));
  tab('Scratchpad');
  await act(async () => respond(json({ ...hostConfig, revision: 'host-2',
    health: { ...health, has_ingest_token: true }, ingest_token: 'once-only' })));
  expect((await screen.findByDisplayValue('once-only')).readOnly).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Close token dialog', exact: true }));
  tab('Host configuration');
  section = await form('Health data');
  expect(section.getByText('Configured', { exact: true })).toBeTruthy();
  expect(screen.queryByDisplayValue('once-only')).toBeNull();
});

it('confirms local-only access, saves IPv6 scope alone, and keeps the restart banner across tabs', async () => {
  const invoke = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  mockHub((path, method, payload) => path === setup && method === 'PATCH'
    ? json({ ...hostConfig, ...payload, restart_required: true }) : undefined);
  openSettings('host', { canRestart: true });
  const network = await form('Network');
  expect(save(network).disabled).toBe(true);
  fireEvent.click(network.getByRole('button', { name: 'Local only' }));
  let modal = within(screen.getByRole('dialog', { name: 'Allow local access only?' }));
  expect(modal.getByText(/Mac agents will lose access/)).toBeTruthy();
  const dialog = screen.getByRole('dialog', { name: 'Allow local access only?' });
  expect(document.getElementById(dialog.getAttribute('aria-describedby')).textContent).toMatch(/Tailscale Serve will also stop/);
  fireEvent.click(modal.getByRole('button', { name: 'Cancel' }));
  expect(save(network).disabled).toBe(true);

  fireEvent.click(network.getByRole('button', { name: 'Local only' }));
  modal = within(screen.getByRole('dialog', { name: 'Allow local access only?' }));
  fireEvent.click(modal.getByRole('button', { name: 'Confirm' }));
  expect(writes).toEqual([]);
  fireEvent.click(save(network));
  expect(await network.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', setup, { host: '::1', local_only: true }]]);
  tab('Scratchpad');
  expect(screen.getByText('Some settings require a Vitals restart.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Restart now' }));
  await waitFor(() => expect(invoke).toHaveBeenCalledWith('restart_desktop_hub', { ticket: expect.anything() }));
});

it('can remove a configured Serve rule whose upstream is unavailable', async () => {
  const state = { installed: true, logged_in: true, dns_name: 'hub.example.ts.net', serve_enabled: false };
  mockHub(path => path === '/api/setup/tailscale' ? json({ ...state, serve_configured: true, error: 'Unavailable' })
    : path === '/api/setup/tailscale/serve' ? json(state) : undefined);
  openSettings('host');
  await screen.findByText('Serve is configured, but Vitals is unreachable.');
  fireEvent.click(await screen.findByRole('button', { name: 'Turn off Serve HTTPS' }));
  await screen.findByRole('button', { name: t('开启 Serve HTTPS') });
  expect(writes).toEqual([['POST', '/api/setup/tailscale/serve', { enabled: false }]]);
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

it('validates paired task thresholds before saving from a host session', async () => {
  mockHub((path, method, payload) => path === task && method === 'PATCH'
    ? json({ ...taskConfig, ...payload }) : undefined);
  openSettings('alerts');
  const detection = await form('Task detection');
  change(detection.getByRole('spinbutton', { name: 'Low load' }), '80');
  expect(detection.getByRole('alert').textContent).toMatch(/must be below/);
  fireEvent.click(save(detection));
  expect(writes).toEqual([]);
  change(detection.getByRole('spinbutton', { name: 'High load' }), '90');
  fireEvent.click(detection.getByRole('button', { name: 'GPU' }));
  fireEvent.click(save(detection));
  expect(await detection.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', task, { low_percent: 80, high_percent: 90, source: 'gpu' }]]);
});

it('hides host-only settings and skips their requests on loopback without a host session', () => {
  const fetch = mockHub();
  openSettings('alerts', { hostSession: false });
  expect(screen.getByText(/Some settings can only be changed on the host/)).toBeTruthy();
  for (const name of ['Host configuration', 'Alerts', 'Scratchpad', 'Overview']) {
    expect(screen.queryByRole('tab', { name })).toBeNull();
  }
  for (const name of ['Task detection', 'Push notifications', 'Upload limit', 'Exchange rates']) {
    expect(screen.queryByRole('form', { name })).toBeNull();
  }
  tab('System status');
  expect(screen.queryByRole('form', { name: 'Power and fans' })).toBeNull();
  expect(screen.queryByText('Hardware monitoring')).toBeNull();
  const paths = fetch.mock.calls.map(([url]) => new URL(url).pathname);
  for (const path of [task, rates, setup, powerPlans]) expect(paths).not.toContain(path);
  expect(writes).toEqual([]);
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
    ['PATCH', setup, { lhm: { fan_mapping: { '/custom/fan': 'pump' } }, revision: 'host-1' }]]);
});

it('maps mode errors to a specific path input and retries only the unsaved part of the section', async () => {
  let rejected = false;
  mockHub((path, method, payload) => {
    if (path === setup && method === 'PATCH') return json({ ...hostConfig, ...payload, restart_required: true, revision: 'host-2' });
    if (path !== modes) return undefined;
    if (!rejected) {
      rejected = true;
      return json({ detail: 'custom_modes.stream.fan_profile 指定的文件不存在或无法访问' }, 422);
    }
    return json({ power_modes: { ...hostConfig.power_modes, ...payload.custom_modes }, restart_required: false, revision: 'host-3' });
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
  expect(screen.getByText(/Restart Vitals the same way you started it/)).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Restart now' })).toBeNull();
  change(profile, 'C:\\Fans\\stream.json');
  fireEvent.click(save(power));
  expect(await power.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([
    ['PATCH', setup, { fancontrol_mode_sensor: true, revision: 'host-1' }],
    ['PUT', modes, { custom_modes: { stream: { guid: 'plan-one', fan_profile: 'C:\\Fans\\missing.json' } }, revision: 'host-2' }],
    ['PUT', modes, { custom_modes: { stream: { guid: 'plan-one', fan_profile: 'C:\\Fans\\stream.json' } }, revision: 'host-2' }],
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

it('saves the base and ordered targets from a host session and attributes provider errors to the base', async () => {
  let rejected = false;
  mockHub((path, method, payload) => {
    if (path !== rates) return undefined;
    if (method === 'GET') return json({ ...ratesConfig, currencies: ['CAD', 'EUR', 'USD', 'CNY'] });
    if (!rejected) {
      rejected = true;
      return json({ detail: '汇率服务不支持所选基准币种' }, 422);
    }
    return json({ ...ratesConfig, ...payload, restart_required: true });
  });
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
  expect(writes.at(-1)).toEqual(['PATCH', rates, { base_currency: 'EUR', target_currencies: ['USD', 'JPY'], revision: 'rates-1' }]);
  expect(screen.getByText(/Restart Vitals the same way you started it/)).toBeTruthy();
});

it('shows a custom binding with both presets available and allows saving the displayed port to repair it', async () => {
  const config = { ...hostConfig, host: '192.168.1.5', config_error: '已保存的端口无效，当前使用实际监听端口，请保存有效的端口' };
  mockHub((path, method, payload) => path === setup && method === 'PATCH'
    ? json({ ...config, ...payload, config_error: null }) : undefined, { config });
  openSettings('host');
  const network = await form('Network');
  expect(network.getByRole('button', { name: 'Custom: 192.168.1.5', pressed: true }).disabled).toBe(true);
  expect(network.getByRole('button', { name: 'Local and Tailscale (recommended)', pressed: false }).disabled).toBe(false);
  expect(network.getByRole('button', { name: 'Local only', pressed: false }).disabled).toBe(false);
  expect(save(network).disabled).toBe(false);
  fireEvent.click(save(network));
  expect(await network.findByText('Saved')).toBeTruthy();
  expect(writes).toEqual([['PATCH', setup, { port: 3993 }]]);
  fireEvent.click(network.getByRole('button', { name: 'Local and Tailscale (recommended)' }));
  expect(network.getByRole('button', { name: 'Local and Tailscale (recommended)', pressed: true })).toBeTruthy();
});

it('refreshes the clean base on focus and keeps the reordered targets through a revision conflict', async () => {
  let saved = ratesConfig;
  mockHub((path, method, patch) => {
    if (path !== rates) return undefined;
    if (method === 'GET') return json(saved);
    if (patch.revision !== saved.revision) return json({ code: 'config_changed' }, 409);
    saved = { ...saved, ...patch, revision: 'rates-3' };
    return json(saved);
  });
  openSettings('overview');
  const exchange = await form('Exchange rates');
  fireEvent.click(exchange.getByRole('button', { name: 'Move USD up' }));
  saved = { ...saved, base_currency: 'EUR', target_currencies: ['CNY', 'USD', 'JPY'], revision: 'rates-2' };
  fireEvent(window, new Event('focus'));
  await waitFor(() => expect(exchange.getByRole('textbox', { name: 'Base currency' }).value).toBe('EUR'));
  fireEvent.click(save(exchange));
  expect(await exchange.findByText('Settings changed on another device and have been reloaded.')).toBeTruthy();
  expect(exchange.getAllByRole('listitem').map((row) => row.firstElementChild.textContent)).toEqual(['USD', 'CNY']);
  expect(writes.at(-1)[2]).toEqual({ target_currencies: ['USD', 'CNY'], revision: 'rates-1' });
  expect(save(exchange).disabled).toBe(true);
  expect(exchange.getByText('CNY, USD, JPY')).toBeTruthy();
  fireEvent.click(exchange.getByRole('button', { name: 'Use the other device’s list' }));
  expect(exchange.getAllByRole('listitem').map(row => row.firstElementChild.textContent)).toEqual(['CNY', 'USD', 'JPY']);
  expect(save(exchange).disabled).toBe(true);
});

it('keeps the slot edit on conflict and uses refreshed clean slots when retrying', async () => {
  let saved = { ...plans, plans: [...plans.plans, { guid: 'plan-two', name: 'Balanced' }] };
  mockHub((path, method, patch) => {
    if (path === powerPlans) return json(saved);
    if (path !== slots) return undefined;
    if (patch.revision !== saved.revision) return json({ code: 'config_changed' }, 409);
    const { revision, ...assignments } = patch;
    saved = { ...saved, slots: assignments, revision: 'slots-3' };
    return json({ slots: assignments, revision: saved.revision });
  });
  openSettings('system');
  const power = await form('Power mode');
  const [silent, balanced] = power.getAllByRole('combobox');
  change(silent, 'plan-two');
  saved = { ...saved, slots: { ...saved.slots, balanced: 'plan-one' }, revision: 'slots-2' };
  fireEvent(document, new Event('visibilitychange'));
  await waitFor(() => expect(balanced.value).toBe('plan-one'));
  fireEvent.click(save(power));
  expect(await power.findByText('Settings changed on another device and have been reloaded.')).toBeTruthy();
  expect(silent.value).toBe('plan-two');
  fireEvent.click(save(power));
  expect(await power.findByText('Saved')).toBeTruthy();
  expect(writes.at(-1)[2]).toEqual({ silent: 'plan-two', balanced: 'plan-one', performance: null, revision: 'slots-2' });
});

it('shows a rejected provider target beside the target list', async () => {
  mockHub((path, method) => path === rates && method === 'PATCH'
    ? json({ detail: '目标币种包含汇率服务不支持的代码' }, 422) : undefined);
  openSettings('overview');
  const exchange = await form('Exchange rates');
  change(exchange.getByRole('textbox', { name: 'Target currency code' }), 'ZZZ');
  fireEvent.click(exchange.getByRole('button', { name: 'Add' }));
  fireEvent.click(save(exchange));
  expect((await within(exchange.getByRole('group', { name: 'Target currencies' })).findByRole('alert')).textContent)
    .toMatch(/doesn’t support one or more target currencies/);
});

it('uses the outgoing notification patch for dirty state and keeps Bark disclosure open when correcting an error', async () => {
  mockHub((path, method) => path === setup && method === 'PATCH'
    ? json({ detail: 'Bark 模板无效' }, 422) : undefined, { config: {
    ...hostConfig, webhook: { ...hostConfig.webhook, daily_briefing_time: '08:30' },
  } });
  openSettings('alerts');
  const push = await form('Push notifications');
  const briefing = push.getByLabelText('Daily briefing notification time (Bark only)');
  expect(briefing.value).toBe('08:30');
  expect(briefing.disabled).toBe(true);
  fireEvent.click(push.getByRole('button', { name: 'Bark' }));
  change(push.getByLabelText('Bark device key'), 'old-key');
  fireEvent.click(push.getByRole('button', { name: 'JSON Webhook' }));
  expect(save(push).disabled).toBe(true);
  expect(writes).toEqual([]);
  fireEvent.click(push.getByRole('button', { name: 'Bark' }));
  expect(briefing.disabled).toBe(false);
  change(push.getByLabelText('Bark device key'), '');
  fireEvent.click(save(push));
  await push.findByRole('alert');
  const template = push.getByLabelText('Bark template');
  expect(template.closest('details').open).toBe(true);
  change(template, 'https://api.day.app/{title}/{body}');
  expect(template.closest('details').open).toBe(true);
  expect(writes.at(-1)[2]).toEqual({ webhook: { kind: 'bark' } });
});

it('ignores a test result from before the notification destination was saved', async () => {
  let finishTest;
  mockHub((path, method, payload) => {
    if (path === notifications) return new Promise((resolve) => { finishTest = resolve; });
    if (path === setup && method === 'PATCH') return json({ ...hostConfig, webhook: {
      ...hostConfig.webhook, json_url_host: new URL(payload.webhook.json_url).host,
    } });
    return undefined;
  });
  openSettings('alerts');
  const push = await form('Push notifications');
  fireEvent.click(push.getByRole('button', { name: 'Send test notification' }));
  fireEvent.click(push.getByRole('button', { name: 'Replace' }));
  change(push.getByRole('textbox', { name: 'JSON Webhook URL' }), 'https://new.example/hooks');
  fireEvent.click(save(push));
  await push.findByText('Configured · new.example');
  await act(async () => finishTest(json({ ok: true })));
  expect(push.queryByText('Test notification sent')).toBeNull();
});
