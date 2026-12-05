import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog, useAppearance } from '../src/appearance.jsx';
import { setLocale, t } from '../src/i18n/messages.js';
import { version } from '../package.json';

const versionInfo = (version, platform = 'windows') => ({ version, platform, desktop: true });
const release = (channel, currentVersion, update = false) => ({
  channel, current_version: currentVersion, latest_version: update ? '3.5.0-beta.2' : '3.4.0',
  latest_prerelease: update, has_update: update, release_url: 'https://example.org/release', download_url: 'https://example.org/release',
});

function Settings({ hub, hubReady = true }) {
  const appearance = useAppearance(null, hub, hubReady);
  return <AppearanceDialog appearance={appearance} initialCategory="about" />;
}

beforeEach(() => {
  vi.stubGlobal('__VITALS_DESKTOP_PLATFORM__', 'windows');
  localStorage.clear();
  setLocale('en-US');
});
afterEach(() => localStorage.clear());

it('uses the hub version for the default and the package version if the hub request fails', async () => {
  localStorage.setItem('pcc-appearance', JSON.stringify({ autoUpdateCheck: false }));
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({})));
  const view = render(<Settings hub={null} hubReady={false} />);
  expect(screen.getByRole('button', { name: 'Check for updates' }).disabled).toBe(true);
  view.rerender(<Settings hub={versionInfo('3.4.0')} />);
  expect(screen.getByRole('button', { name: 'Stable', pressed: true })).toBeTruthy();
  view.unmount();
  render(<Settings hub={null} />);
  const defaultName = /-beta\.\d+$/.test(version) ? 'Beta' : 'Stable';
  expect(screen.getByRole('button', { name: defaultName, pressed: true })).toBeTruthy();
});

it.each([['aarch64', '下载安装包'], ['x86_64', '查看发布页'], [undefined, '查看发布页']])(
  'selects the stable channel and an appropriate Mac download for %s', async (architecture, label) => {
    const hub = { ...versionInfo('3.5.0', 'macos'), architecture: 'arm64' };
    const local = { ...hub, architecture };
    vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue(local) } });
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...release('stable', hub.version),
      latest_version: '3.6.0', download_url: 'https://example.org/mac-arm.dmg' })));
    render(<Settings hub={hub} />);
    expect((await screen.findByRole('link', { name: t(label) })).href).toBe(
      label === '查看发布页' ? 'https://example.org/release' : 'https://example.org/mac-arm.dmg');
    expect(screen.getByRole('button', { name: 'Stable', pressed: true })).toBeTruthy();
  });

it('uses the desktop channel, checks a newly selected channel and keeps each channel’s result separate', async () => {
  const running = '3.5.0-beta.1';
  const hubVersion = '3.6.0';
  vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue(versionInfo(running, 'macos')) } });
  let completeBeta;
  const pendingBeta = new Promise((resolve) => { completeBeta = resolve; });
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    if (url.pathname !== '/api/system/update/check') return Response.json({});
    const channel = url.searchParams.get('channel');
    calls.push(channel);
    return channel === 'beta' ? pendingBeta : Response.json(release('stable', hubVersion));
  }));
  const view = render(<Settings hub={versionInfo(hubVersion)} />);
  await waitFor(() => expect(calls).toEqual(['beta']));
  expect(screen.getByText(/v3\.5\.0 beta 1.*macOS/)).toBeTruthy();
  expect(screen.getByText('Beta builds get new features earlier but may be less stable.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Stable' }));
  expect(await screen.findByText(/You’re running a beta/)).toBeTruthy();
  expect(calls).toEqual(['beta', 'stable']);
  expect(screen.getByText('Only stable releases.')).toBeTruthy();
  const beta = { ...release('beta', hubVersion, true), latest_version: '3.5.0-beta.10', latest_build: '3.5.0-beta.10',
    has_update: false, download_url: 'https://example.org/windows.exe' };
  await act(async () => { completeBeta(Response.json(beta)); });
  expect(screen.queryByText(/3\.5\.0 beta 10 is available/)).toBeNull();
  expect(screen.queryByRole('img', { name: 'Update available' })).toBeNull();
  expect(JSON.parse(localStorage.getItem(`vitals-release-check-${version}-beta`)).result.has_update).toBe(true);
  expect(JSON.parse(localStorage.getItem(`vitals-release-check-${version}-stable`)).result.has_update).toBe(false);
  expect(JSON.parse(localStorage.getItem('pcc-appearance')).updateChannel).toBe('stable');
  view.unmount();
  render(<Settings hub={versionInfo(hubVersion)} />);
  await screen.findByText(/You’re running a beta/);
  expect(calls).toEqual(['beta', 'stable']);
  fireEvent.click(screen.getByRole('button', { name: 'Beta' }));
  const card = await screen.findByRole('status');
  expect(card.textContent).toContain('v3.5.0 beta 10 is available');
  expect(card.querySelector('.agent-version-badge')?.textContent).toBe('Beta');
  expect(screen.getByRole('link', { name: 'View release' }).href).toBe(beta.release_url);
  expect(screen.getByRole('img', { name: 'Update available' })).toBeTruthy();
});

it('waits for hub architecture before starting an automatic installer check', async () => {
  vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue({ ...versionInfo('3.5.0'), architecture: 'x86_64' }) } });
  const fetch = vi.fn(async () => Response.json(release('stable', '3.5.0')));
  vi.stubGlobal('fetch', fetch);
  const view = render(<Settings hub={null} hubReady={false} />);
  await act(async () => {});
  const checks = () => fetch.mock.calls.filter(([url]) => url.pathname.endsWith('/update/check'));
  expect(checks()).toHaveLength(0);
  view.rerender(<Settings hub={{ ...versionInfo('3.5.0'), architecture: 'x64' }} />);
  await waitFor(() => expect(checks()).toHaveLength(1));
});

it('normalizes the unscoped Stable result and honors its throttle without using it for Beta', async () => {
  const running = '3.4.0';
  const { channel, ...legacyResult } = { ...release('stable', running, true), latest_version: '3.5', latest_build: '3.5.0' };
  localStorage.setItem(`vitals-release-check-${version}`, JSON.stringify({ at: Date.now(), result: legacyResult }));
  const check = vi.fn(async () => Response.json(release('beta', running)));
  vi.stubGlobal('fetch', vi.fn(async (url) => url.pathname.endsWith('/update/check') ? check(url) : Response.json({})));
  render(<Settings hub={versionInfo(running)} />);
  expect(screen.getByText('v3.5 is available')).toBeTruthy();
  expect(screen.getByRole('img', { name: 'Update available' })).toBeTruthy();
  expect(check).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Beta' }));
  await waitFor(() => expect(check).toHaveBeenCalledOnce());
  expect(check.mock.calls[0][0].searchParams.get('channel')).toBe('beta');
  expect(screen.queryByText('v3.5 is available')).toBeNull();
});

it('checks inferred channel changes only when automatic checks are enabled and visible', async () => {
  localStorage.setItem('pcc-appearance', JSON.stringify({ autoUpdateCheck: false }));
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  const running = '3.4.0';
  const check = vi.fn(async (url) => Response.json(release(url.searchParams.get('channel'), running)));
  vi.stubGlobal('fetch', vi.fn(async (url) => url.pathname.endsWith('/update/check') ? check(url) : Response.json({})));
  const view = render(<Settings hub={null} />);
  view.rerender(<Settings hub={versionInfo(running)} />);
  expect(screen.getByRole('button', { name: 'Stable', pressed: true })).toBeTruthy();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  expect(check).not.toHaveBeenCalled();
  hidden.mockReturnValue(true);
  fireEvent.click(screen.getByRole('switch', { name: 'Check for updates automatically' }));
  expect(check).not.toHaveBeenCalled();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  await waitFor(() => expect(check).toHaveBeenCalledOnce());
  expect(check.mock.calls[0][0].searchParams.get('channel')).toBe('stable');
  fireEvent.click(screen.getByRole('switch', { name: 'Check for updates automatically' }));
  hidden.mockReturnValue(true);
  fireEvent.click(screen.getByRole('button', { name: 'Beta' }));
  await waitFor(() => expect(check).toHaveBeenCalledTimes(2));
  expect(check.mock.calls[1][0].searchParams.get('channel')).toBe('beta');
});
