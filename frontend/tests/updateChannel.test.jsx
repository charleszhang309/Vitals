import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AboutSettings } from '../src/AboutSettings.jsx';
import { useAppearance } from '../src/appearance.jsx';
import { setLocale } from '../src/i18n/messages.js';
import { version } from '../package.json';

const versionInfo = (version) => ({ version, platform: 'windows', desktop: true });
const release = (channel, currentVersion, update = false) => ({
  channel, current_version: currentVersion, latest_version: update ? '3.5.0-beta.2' : '3.4.0',
  latest_prerelease: update, has_update: update, release_url: 'https://example.org/release', download_url: 'https://example.org/release',
});

function Settings({ hub, hubReady = true }) {
  const appearance = useAppearance(null, hub, hubReady);
  return <AboutSettings updates={appearance.updates} releaseIdentity={appearance.releaseIdentity} channel={appearance.updateChannel}
    enabled={appearance.preferences.autoUpdateCheck} onToggle={(value) => appearance.update('autoUpdateCheck', value)}
    onChannel={(value) => appearance.update('updateChannel', value)} />;
}

beforeEach(() => {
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

it('uses the desktop channel, checks a newly selected channel and keeps each channel’s result separate', async () => {
  const running = '3.5.0-beta.1';
  vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue(versionInfo(running)) } });
  let completeBeta;
  const pendingBeta = new Promise((resolve) => { completeBeta = resolve; });
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    if (url.pathname !== '/api/system/update/check') return Response.json({});
    const channel = url.searchParams.get('channel');
    calls.push(channel);
    return channel === 'beta' ? pendingBeta : Response.json(release('stable', running));
  }));
  const view = render(<Settings hub={versionInfo('3.4.0')} />);
  await waitFor(() => expect(calls).toEqual(['beta']));
  expect(screen.getByText('Beta builds get new features earlier but may be less stable.')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Stable' }));
  expect(await screen.findByText(/You’re running a beta/)).toBeTruthy();
  expect(calls).toEqual(['beta', 'stable']);
  expect(screen.getByText('Only stable releases.')).toBeTruthy();
  await act(async () => { completeBeta(Response.json(release('beta', running, true))); });
  expect(screen.queryByText(/3\.5\.0 beta 2 is available/)).toBeNull();
  expect(JSON.parse(localStorage.getItem(`vitals-release-check-${version}-beta`)).result.has_update).toBe(true);
  expect(JSON.parse(localStorage.getItem(`vitals-release-check-${version}-stable`)).result.has_update).toBe(false);
  expect(JSON.parse(localStorage.getItem('pcc-appearance')).updateChannel).toBe('stable');
  view.unmount();
  render(<Settings hub={versionInfo('3.4.0')} />);
  await screen.findByText(/You’re running a beta/);
  expect(calls).toEqual(['beta', 'stable']);
  fireEvent.click(screen.getByRole('button', { name: 'Beta' }));
  const card = await screen.findByRole('status');
  expect(card.textContent).toContain('v3.5.0 beta 2 is available');
  expect(card.querySelector('.agent-version-badge')?.textContent).toBe('Beta');
});
