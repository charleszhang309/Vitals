import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog, AppearanceFrame, useAppearance } from '../src/appearance.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { languageKey, setLocale, t } from '../src/i18n/messages.js';
import { request } from '../src/api.js';
import useOverviewResource from '../src/useOverviewResource.js';

const infoPath = '/api/system/info';
const configPath = '/api/setup/config';
const ratesPath = '/api/rates/settings';
const cleanupPath = '/api/scratchpad/settings';
const updatePath = '/api/system/update/check';
const desktop = { platform: 'windows', version: '3.5.0-beta.6', desktop: true };
const hub = { device_id: 'hub', platform: 'windows', name: 'Hub', online: true };
const devices = [{ device_id: 'mac', name: 'Studio Mac', online: false, snapshot: { name: 'Studio Mac' } }];

function mockHub(info, handle = () => undefined) {
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async (url, { method = 'GET' }) => {
    calls.push([method, url.pathname]);
    const response = handle(url.pathname, method);
    if (response) return response;
    if (url.pathname === infoPath) return Response.json({ name: 'Vitals-Hub', ...info });
    if (url.pathname === cleanupPath) return Response.json({ retention_days: 7 });
    if (url.pathname === ratesPath) return Response.json({ base_currency: 'CAD', target_currencies: ['USD'] });
    return Response.json({});
  }));
  return calls;
}

function Settings({ initial = 'appearance' }) {
  const info = useOverviewResource(infoPath, null);
  const appearance = useAppearance(null, desktop, true);
  return <I18nProvider><AppearanceFrame appearance={appearance} systemInfo={info}>
    <AppearanceDialog appearance={appearance} initialCategory={initial} onClose={() => {}} telemetry={{}}
      ai={{ settings: {} }} deviceSettings={{ hub, devices, aliases: {}, defaultDevice: appearance.preferences.defaultDevice,
        onDefault: (value) => appearance.update('defaultDevice', value) }} />
  </AppearanceFrame></I18nProvider>;
}

const tab = (key) => screen.getByRole('tab', { name: t(key) });
const prefs = () => JSON.parse(localStorage.getItem('pcc-appearance'));
beforeEach(() => {
  localStorage.clear();
  setLocale('en-US');
});
afterEach(() => localStorage.clear());

it.each([375, 768, 1280].flatMap((width) => ['zh-CN', 'en-US'].map((locale) => [width, locale])))(
  'shows device settings and the named host at %ipx in %s with a missing session flag', async (width, locale) => {
    vi.stubGlobal('innerWidth', width);
    localStorage.setItem(languageKey, locale);
    setLocale(locale);
    const calls = mockHub({ direct_host: true });
    render(<Settings initial="alerts" />);
    expect(await screen.findByText('Vitals-Hub')).toBeTruthy();
    expect(screen.getByText(t('部分设置只能在主机上更改'), { exact: false }).textContent).toContain('Vitals-Hub');
    expect(tab('本设备显示').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByText(t('这些设置只影响当前设备。'))).toBeTruthy();
    expect(screen.getAllByRole('tab').map((node) => node.textContent)).toEqual(
      ['本设备显示', '壁纸', '系统状态', '关于'].map((key) => t(key)));
    fireEvent.click(tab('系统状态'));
    expect(screen.queryByRole('button', { name: t('移除') })).toBeNull();
    expect(screen.queryByText(t('数据备份与迁移'))).toBeNull();
    fireEvent.click(tab('关于'));
    expect(screen.queryByRole('button', { name: t('查找更新') })).toBeNull();
    expect(screen.queryByText(t('更新渠道'))).toBeNull();
    expect(calls.some(([, path]) => [configPath, ratesPath, cleanupPath, updatePath].includes(path))).toBe(false);
  });

it('persists display, overview, default device and target-specific Deck choices locally', async () => {
  const calls = mockHub({ host_session: false });
  localStorage.setItem('vitals.deck.pauseAutoSwitch.hub', '1');
  render(<Settings />);
  await screen.findByText('Vitals-Hub');
  fireEvent.click(within(screen.getByRole('group', { name: t('外观') })).getByRole('button', { name: t('深色') }));
  fireEvent.change(screen.getByRole('combobox', { name: t('默认主控设备') }), { target: { value: 'mac' } });
  fireEvent.click(screen.getByText(t('今日概览'), { selector: 'summary' }));
  fireEvent.click(screen.getByRole('switch', { name: t('主机状态条') }));
  fireEvent.change(screen.getByRole('combobox', { name: t('{p1}卡片尺寸', { p1: t('天气') }) }), { target: { value: 'wide' } });
  fireEvent.click(screen.getByRole('button', { name: t('下移{p1}', { p1: t('天气') }) }));
  expect(prefs()).toMatchObject({ theme: 'dark', defaultDevice: 'mac', widgets: { host: false }, cardWidths: { weather: 'wide' } });
  expect(prefs().cardOrder.indexOf('weather')).toBe(1);
  fireEvent.click(screen.getByRole('switch', { name: t('沉浸模式') }));
  fireEvent.click(screen.getByRole('switch', { name: t('暂停 {p1} 的自动场景切换', { p1: 'Studio Mac' }) }));
  expect(localStorage.getItem('vitals.deck.zen')).toBe('1');
  expect(localStorage.getItem('vitals.deck.pauseAutoSwitch.mac')).toBe('1');
  expect(localStorage.getItem('vitals.deck.pauseAutoSwitch.hub')).toBe('1');
  expect(calls.every(([method]) => method === 'GET')).toBe(true);
});

it.each(['windows', 'macos'])('shows update controls in the remote %s desktop app', async (platform) => {
  vi.stubGlobal('__VITALS_DESKTOP_PLATFORM__', platform);
  const calls = mockHub({ host_session: false });
  render(<Settings initial="about" />);
  expect(await screen.findByText('Vitals-Hub')).toBeTruthy();
  expect(screen.getByRole('button', { name: t('查找更新') })).toBeTruthy();
  expect(screen.getByRole('group', { name: t('更新渠道') })).toBeTruthy();
  expect(calls.filter(([, path]) => path === updatePath)).toHaveLength(1);
});

it('shows host controls on C1 and refreshes system/info after a rejected save', async () => {
  const info = { host_session: true, direct_host: false };
  const calls = mockHub(info, (path, method) => {
    if (path === cleanupPath && method === 'PATCH') {
      info.host_session = false;
      return Response.json({ code: 'host_only', detail: '只能在主机上更改' }, { status: 403 });
    }
  });
  render(<Settings initial="scratchpad" />);
  await screen.findByRole('tab', { name: t('主机配置') });
  expect(screen.queryByText(t('部分设置只能在主机上更改'))).toBeNull();
  expect(calls).toContainEqual(['GET', configPath]);
  const retention = screen.getByRole('combobox', { name: t('中转站自动清理') });
  await waitFor(() => expect(retention.value).toBe('7'));
  fireEvent.change(retention, { target: { value: '30' } });
  expect(await screen.findByRole('alert')).toHaveProperty('textContent', t('只能在主机上更改'));
  expect(await screen.findByText('Vitals-Hub')).toBeTruthy();
  expect(screen.queryByRole('tab', { name: t('主机配置') })).toBeNull();
  expect(tab('本设备显示').getAttribute('aria-selected')).toBe('true');
  expect(calls.filter(([, path]) => path === infoPath)).toHaveLength(2);
  expect(calls.filter(([method]) => method !== 'GET')).toEqual([['PATCH', cleanupPath]]);
});

it('keeps shared wallpaper editable on a remote browser and preserves unrelated save errors', async () => {
  const calls = mockHub({ host_session: false }, (path, method) => {
    if (path === '/api/wallpaper') return method === 'DELETE'
      ? Response.json({ code: 'forbidden', detail: 'Wallpaper unavailable' }, { status: 403 })
      : Response.json({ version: 'existing' });
  });
  render(<Settings initial="wallpaper" />);
  await screen.findByText('Vitals-Hub');
  fireEvent.click(screen.getByRole('button', { name: t('恢复默认背景') }));
  expect(await screen.findByRole('alert')).toHaveProperty('textContent', 'Wallpaper unavailable');
  expect(calls).toContainEqual(['DELETE', '/api/wallpaper']);
  expect(calls.filter(([, path]) => path === infoPath)).toHaveLength(1);
});

it('keeps the active public panel and its focused nickname draft when host discovery finishes', async () => {
  let finish;
  mockHub({}, path => {
    if (path === infoPath) return new Promise(resolve => { finish = resolve; });
    if (path === configPath) return new Promise(() => {});
    if (path === cleanupPath) return Response.json({ code: 'host_only' }, { status: 403 });
  });
  render(<Settings />);
  fireEvent.click(tab('系统状态'));
  const name = screen.getByRole('textbox', { name: t('{p1} 的昵称', { p1: 'Studio Mac' }) });
  name.focus();
  fireEvent.change(name, { target: { value: 'My desk' } });
  await act(async () => finish(Response.json({ host_session: true })));
  expect(tab('主机配置')).toBeTruthy();
  expect(tab('系统状态').getAttribute('aria-selected')).toBe('true');
  expect(document.activeElement).toBe(name);
  expect(name.value).toBe('My desk');
  fireEvent.click(screen.getByRole('button', { name: t('移除') }));
  expect(screen.getByRole('dialog', { name: t('移除离线设备') })).toBeTruthy();
  await act(async () => { await expect(request(cleanupPath)).rejects.toMatchObject({ status: 403 }); });
  expect(screen.queryByRole('dialog', { name: t('移除离线设备') })).toBeNull();
  expect(name.isConnected).toBe(true);
  expect(name.value).toBe('My desk');
});

it('drops loaded host config on concurrent denied reads before the single info refresh resolves', async () => {
  let expired = false;
  let finishInfo;
  const calls = mockHub({ host_session: true }, path => {
    if (path === infoPath && expired) return new Promise(resolve => { finishInfo = resolve; });
    if (expired && [configPath, ratesPath].includes(path)) return Response.json({ code: 'host_only' }, { status: 403 });
    if (path === configPath) return Response.json({ upload_limit_mib: 731, restart_required: true });
  });
  render(<Settings initial="scratchpad" />);
  expect(await screen.findByDisplayValue('731')).toBeTruthy();
  expired = true;
  fireEvent(window, new Event('focus'));
  await waitFor(() => expect(finishInfo).toBeTypeOf('function'));
  expect(screen.queryByRole('tab', { name: t('主机配置') })).toBeNull();
  expect(screen.queryByDisplayValue('731')).toBeNull();
  expect(screen.queryByText(t('部分设置需要重启 Vitals 后生效。'))).toBeNull();
  expect(screen.queryByRole('alert')).toBeNull();
  expect(calls.filter(([, path]) => path === infoPath)).toHaveLength(2);
  expired = false;
  const freshConfig = new Promise(() => {});
  fetch.mockImplementation(async url => url.pathname === configPath ? freshConfig : Response.json({}));
  await act(async () => finishInfo(Response.json({ host_session: true })));
  expect(tab('本设备显示').getAttribute('aria-selected')).toBe('true');
  fireEvent.click(tab('中转站'));
  expect(screen.queryByDisplayValue('731')).toBeNull();
});
