// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import App from '../src/App.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';

const release = vi.hoisted(() => ({ enabled: false, hasUpdate: false, channel: 'beta', selected: 'beta' }));
const session = vi.hoisted(() => ({ serverDirect: false, read: vi.fn() }));
vi.mock('../src/appearance.jsx', () => ({
  AppearanceFrame: ({ children }) => children,
  AppearanceDialog: ({ directHost, canRestart }) => <output data-testid="settings-session">{String(directHost)} {String(canRestart)}</output>,
  useAppearance: () => ({
    preferences: { defaultDevice: 'hub', widgets: {}, cardOrder: [], cardWidths: {}, autoUpdateCheck: release.enabled },
    updateChannel: release.selected,
    updates: { result: release.selected === release.channel ? { has_update: release.hasUpdate } : null },
  }),
}));
vi.mock('../src/Clock.jsx', () => ({ HeaderClock: () => null, FocusNotice: () => null, ClockDialog: () => null }));
vi.mock('../src/useOverviewResource.js', () => ({
  default: (path) => ({ read: session.read, data: path === '/api/system/info' ? { direct_host: true, host_session: session.serverDirect } : null }),
}));
vi.mock('../src/useTelemetry.js', () => ({ useTelemetry: () => ({}) }));
vi.mock('../src/useMedia.js', () => ({ useMedia: () => ({}) }));
vi.mock('../src/useFocusTimer.js', () => ({ useFocusTimer: () => ({}) }));
vi.mock('../src/useAiSettings.js', () => ({ useAiSettings: () => ({}) }));
vi.mock('../src/HostControls.jsx', () => ({ usePowerControls: () => ({}) }));
vi.mock('../src/TodayPage.jsx', () => ({ default: () => <h1>Today</h1> }));
vi.mock('../src/ControlPage.jsx', () => ({ default: () => null }));
vi.mock('../src/MonitorPage.jsx', () => ({ default: () => null }));
vi.mock('../src/ScratchpadPage.jsx', () => ({ default: () => <h1>Scratchpad</h1> }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  release.enabled = false;
  release.hasUpdate = false;
  release.selected = release.channel = 'beta';
  session.serverDirect = false;
});

it('marks the settings button only when automatic release checks report an update', () => {
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  const app = <I18nProvider><App /></I18nProvider>;
  const { rerender } = render(app);
  const settings = t('个性化设置');
  const withUpdate = settings + t('（有新版本）');
  release.enabled = true;
  rerender(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('button', { name: settings }).querySelector('.header-update-dot')).toBeNull();
  release.hasUpdate = true;
  rerender(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('button', { name: withUpdate }).querySelector('.header-update-dot')).toBeTruthy();
  release.selected = 'stable';
  rerender(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('button', { name: settings }).querySelector('.header-update-dot')).toBeNull();
  release.channel = 'stable';
  rerender(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('button', { name: withUpdate }).querySelector('.header-update-dot')).toBeTruthy();
  release.enabled = false;
  rerender(<I18nProvider><App /></I18nProvider>);
  expect(screen.queryByRole('button', { name: withUpdate })).toBeNull();
});

it('mounts Scratchpad and scrolls the new tabpanel in the same act', () => {
  const panelsAtScroll = [];
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {
    panelsAtScroll.push(document.querySelector('[role="tabpanel"]')?.id);
  });
  render(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('tabpanel').id).toBe('panel-today');
  const tab = screen.getAllByRole('tab').find((element) => element.id === 'tab-scratchpad');
  act(() => tab.click());
  expect(screen.getByRole('tabpanel', { name: tab.textContent }).id).toBe('panel-scratchpad');
  expect(screen.getByRole('heading', { name: 'Scratchpad' })).toBeTruthy();
  expect(panelsAtScroll.at(-1)).toBe('panel-scratchpad');
});

it.each([
  { serverDirect: false, desktopDirect: true, managed: true, expected: 'false false' },
  { serverDirect: true, desktopDirect: false, managed: false, expected: 'false false' },
  { serverDirect: true, desktopDirect: true, managed: false, expected: 'true false' },
  { serverDirect: true, desktopDirect: true, managed: true, expected: 'true true' },
])('uses both direct session signals and the desktop ownership signal ($expected)', async ({
  serverDirect, desktopDirect, managed, expected,
}) => {
  session.serverDirect = serverDirect;
  const invoke = vi.fn(async (command) => command === 'app_info'
    ? { direct_host: desktopDirect, managed_hub: managed }
    : { mode: 'hub' });
  const fetch = vi.fn(async () => Response.json({ initialized: true }));
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  vi.stubGlobal('fetch', fetch);
  vi.stubGlobal('location', new URL('http://127.0.0.1:3993/'));
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  await act(async () => {
    render(<I18nProvider><App /></I18nProvider>);
  });
  await act(async () => screen.getByRole('button', { name: t('个性化设置') }).click());
  expect(screen.getByTestId('settings-session').textContent).toBe(expected);
  expect(fetch.mock.calls.some(([url]) => url.pathname === '/api/setup/wizard')).toBe(serverDirect && desktopDirect);
});
