import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog } from '../src/appearance.jsx';
import DownloadToast from '../src/DownloadToast.jsx';
import { PowerCard, usePowerControls } from '../src/HostControls.jsx';
import PowerModeSettings from '../src/PowerModeSettings.jsx';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import { postJson, request, sendJson } from '../src/api.js';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale } from '../src/i18n/messages.js';

vi.mock('../src/api.js', async (importOriginal) => ({
  ...await importOriginal(), postJson: vi.fn(), request: vi.fn(), sendJson: vi.fn(),
}));

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('__TAURI__', undefined);
  vi.mocked(request).mockReset().mockResolvedValue({});
  vi.mocked(sendJson).mockReset();
});

it('announces the latest desktop download, routes reveal through IPC and unregisters on unmount', async () => {
  const unlisten = vi.fn();
  const listen = vi.fn().mockResolvedValue(unlisten);
  const invoke = vi.fn().mockResolvedValue(null);
  vi.stubGlobal('__TAURI__', { event: { listen }, core: { invoke } });
  const { unmount } = render(<><dialog open aria-label="Backup" /><DownloadToast /></>);
  const [event, finish, options] = listen.mock.calls[0];
  expect(event).toBe('vitals://download-finished');
  expect(options.target).toEqual({ kind: 'Webview', label: 'main' });

  const id = "completed-download";
  act(() => finish({ payload: { file_name: 'backup.zip', id, success: true } }));
  expect(within(screen.getByRole('dialog', { name: 'Backup' })).getByRole('status').textContent)
    .toBe('Saved to Downloads: backup.zip');
  expect(screen.getByTitle('backup.zip')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Show in folder' }));
  expect(invoke).toHaveBeenCalledWith('reveal_download', { id });

  const path = '/Downloads/legacy.pdf';
  act(() => finish({ payload: { file_name: 'legacy.pdf', path, success: true } }));
  fireEvent.click(screen.getByRole('button', { name: 'Show in folder' }));
  expect(invoke).toHaveBeenLastCalledWith('reveal_download', { path });

  act(() => finish({ payload: { file_name: 'report.pdf', path: null, success: false } }));
  expect(screen.getByRole('alert').textContent).toBe('Download failed: report.pdf');
  expect(screen.queryByRole('button', { name: 'Show in folder' })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'Dismiss download notice' }));
  expect(screen.queryByRole('alert')).toBeNull();
  await act(async () => {});
  unmount();
  expect(unlisten).toHaveBeenCalledOnce();
});

it('pauses the download timer on hover and focus, then uses the remaining time', () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'performance'] });
  try {
    const listen = vi.fn().mockResolvedValue(() => {});
    vi.stubGlobal('__TAURI__', { event: { listen } });
    const { unmount } = render(<DownloadToast />);
    const [, finish] = listen.mock.calls[0];
    act(() => finish({ payload: { file_name: 'log.zip', success: true } }));
    const close = screen.getByRole('button', { name: 'Dismiss download notice' });
    const toast = close.closest('.download-toast');
    act(() => vi.advanceTimersByTime(2000));
    fireEvent.pointerOver(toast);
    act(() => vi.advanceTimersByTime(6000));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => close.focus());
    fireEvent.pointerOut(toast, { relatedTarget: document.body });
    act(() => vi.advanceTimersByTime(6000));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => close.blur());
    act(() => vi.advanceTimersByTime(3999));
    expect(screen.getByRole('status')).toBeTruthy();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.queryByRole('status')).toBeNull();
    unmount();
  } finally {
    vi.useRealTimers();
  }
});

const entry = (id, pinned, text) => ({ id, pinned, text, kind: 'text', created_at: '2026-12-01T00:00:00Z' });

it('previews Scratchpad cleanup, submits only on confirmation and refreshes the pinned list', async () => {
  const pinned = entry(1, true, 'Pinned card');
  const unpinned = entry(2, false, 'Loose card');
  let cleared = false;
  vi.mocked(request).mockImplementation(async (path) => {
    if (path === '/api/scratchpad/clear/preview') return { count: 1, bytes: 1024, ids: [2], generation: "current" };
    if (path === '/api/scratchpad/clear') {
      cleared = true;
      return { deleted: 1, freed_bytes: 1024 };
    }
    return cleared ? [pinned] : [pinned, unpinned];
  });
  render(<I18nProvider><ScratchpadPage /></I18nProvider>);
  const toolbar = screen.getByRole('button', { name: 'Clear' });
  await waitFor(() => expect(toolbar.disabled).toBe(false));
  fireEvent.click(toolbar);
  const dialog = within(await screen.findByRole('dialog', { name: 'Clear Scratchpad' }));
  expect(dialog.getByText(/free about 1 KiB/)).toBeTruthy();
  expect(cleared).toBe(false);
  fireEvent.click(dialog.getByRole('button', { name: 'Clear' }));
  expect(await screen.findByText('Cards cleared: 1')).toBeTruthy();
  expect(request).toHaveBeenCalledWith('/api/scratchpad/clear', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Scratchpad-Generation': 'current' }, body: '[2]' });
  await waitFor(() => expect(toolbar.disabled).toBe(true));
  expect(screen.getByText('Pinned card')).toBeTruthy();
});

it('refuses an older cleanup preview without item IDs', async () => {
  vi.mocked(request).mockImplementation(async path => path.endsWith('/preview') ? { count: 1, bytes: 0 } : [entry(1, false, 'Card')]);
  render(<I18nProvider><ScratchpadPage /></I18nProvider>);
  const clear = screen.getByRole('button', { name: 'Clear' });
  await waitFor(() => expect(clear.disabled).toBe(false));
  fireEvent.click(clear);
  expect(await screen.findByText('Update the hub before clearing the Scratchpad.')).toBeTruthy();
  expect(request.mock.calls.some(([path]) => path.endsWith('/clear'))).toBe(false);
});

it('requires a fresh confirmation after the hub rejects an expired Scratchpad preview', async () => {
  let previews = 0;
  const submitted = [];
  vi.mocked(request).mockImplementation(async (path, options) => {
    if (path.endsWith('/preview')) {
      previews += 1;
      return { count: 1, bytes: 0, ids: [previews], generation: String(previews) };
    }
    if (path.endsWith('/clear')) {
      submitted.push([options.headers['X-Scratchpad-Generation'], JSON.parse(options.body)]);
      if (submitted.length === 1) throw Object.assign(new Error('Preview expired'), {
        status: 409, detail: '中转站已重新载入，请重新预览清理内容。',
      });
      return { deleted: 1 };
    }
    return [entry(1, false, 'Loose card')];
  });
  render(<I18nProvider><ScratchpadPage /></I18nProvider>);
  const toolbar = screen.getByRole('button', { name: 'Clear' });
  await waitFor(() => expect(toolbar.disabled).toBe(false));
  fireEvent.click(toolbar);
  const dialog = within(await screen.findByRole('dialog', { name: 'Clear Scratchpad' }));
  const confirm = dialog.getByRole('button', { name: 'Clear' });
  fireEvent.click(confirm);
  expect((await dialog.findByRole('alert')).textContent).toBe('Preview expired');
  expect(confirm.disabled).toBe(true);
  fireEvent.click(confirm);
  expect(submitted).toEqual([['1', [1]]]);
  fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  fireEvent.click(toolbar);
  const fresh = within(await screen.findByRole('dialog', { name: 'Clear Scratchpad' }));
  fireEvent.click(fresh.getByRole('button', { name: 'Clear' }));
  expect(submitted).toEqual([['1', [1]], ['2', [2]]]);
});

it('coalesces slow Scratchpad polling and shows the first completed list', async () => {
  vi.useFakeTimers();
  try {
    let finish;
    vi.mocked(request).mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    render(<I18nProvider><ScratchpadPage /></I18nProvider>);
    act(() => { vi.advanceTimersByTime(12000); window.dispatchEvent(new Event('focus')); });
    expect(request.mock.calls.filter(([p]) => p === '/api/scratchpad')).toHaveLength(1);
    await act(async () => finish([entry(1, false, 'Slow card')]));
    expect(screen.getByText('Slow card')).toBeTruthy();
    expect(request.mock.calls.filter(([p]) => p === '/api/scratchpad')).toHaveLength(2);
  } finally { vi.useRealTimers(); }
});

it('shows a Scratchpad clear error inside the confirmation and omits the size for text', async () => {
  vi.mocked(request).mockImplementation(async (path) => {
    if (path.endsWith('/preview')) return { count: 1, bytes: 0, ids: [1], generation: 'current' };
    if (path.endsWith('/clear')) throw Object.assign(new Error('The file is in use.'), {
      status: 409, detail: '文件正在使用或无法移动，请稍后重试',
    });
    return [entry(1, false, 'Loose card')];
  });
  render(<I18nProvider><ScratchpadPage /></I18nProvider>);
  const toolbar = screen.getByRole('button', { name: 'Clear' });
  await waitFor(() => expect(toolbar.disabled).toBe(false));
  fireEvent.click(toolbar);
  const dialog = within(await screen.findByRole('dialog', { name: 'Clear Scratchpad' }));
  expect(dialog.getByText(/delete all unpinned cards \(1\)/)).toBeTruthy();
  expect(dialog.queryByText(/free about/)).toBeNull();
  fireEvent.click(dialog.getByRole('button', { name: 'Clear' }));
  expect((await dialog.findByRole('alert')).textContent).toBe('The file is in use.');
  expect(dialog.getByRole('button', { name: 'Clear' }).disabled).toBe(false);
});

const slots = { silent: 'eco', balanced: 'standard', performance: null };
const plans = [{ guid: 'eco', name: 'Eco', active: false }, { guid: 'standard', name: 'Standard', active: true }];

it('shows a power-plan load failure and lets the user retry without leaving Settings', async () => {
  vi.mocked(request).mockRejectedValueOnce(new Error('Power plans unavailable'))
    .mockResolvedValueOnce({ plans, slots, overlay: { supported: false } });
  render(<PowerModeSettings />);
  expect(screen.getByRole('status').textContent).toBe('Loading…');
  expect((await screen.findByRole('alert')).textContent).toBe('Couldn’t load power plans');
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  expect(screen.getByRole('status').textContent).toBe('Loading…');
  expect((await screen.findByRole('combobox', { name: 'Silent' })).value).toBe('eco');
  expect(screen.queryByRole('alert')).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it('saves a hidden power slot as null alongside the other assignments', async () => {
  vi.mocked(request).mockResolvedValue({ plans, slots, overlay: { supported: false } });
  vi.mocked(sendJson).mockResolvedValue({ slots: { ...slots, silent: null } });
  const onSaved = vi.fn();
  render(<PowerModeSettings onSaved={onSaved} />);
  const silent = await screen.findByRole('combobox', { name: 'Silent' });
  expect(within(silent).getByRole('option', { name: 'Standard (current)' })).toBeTruthy();
  expect(silent.value).toBe('eco');
  const save = screen.getByRole('button', { name: 'Save' });
  expect(save.disabled).toBe(true);
  fireEvent.change(silent, { target: { value: '' } });
  expect(sendJson).not.toHaveBeenCalled();
  fireEvent.click(save);
  expect(sendJson).toHaveBeenCalledWith('PUT', '/api/control/power/slots', { ...slots, silent: null });
  await waitFor(() => expect(onSaved).toHaveBeenCalledOnce());
  expect(silent.value).toBe('');
});

it('uses the Windows slider note for a single plan with overlay support', async () => {
  vi.mocked(request).mockResolvedValue({ plans: [plans[1]], slots, overlay: { supported: true, active: 'balanced' } });
  render(<PowerModeSettings />);
  expect(await screen.findByText(/uses the Windows 11 power mode slider/)).toBeTruthy();
  expect(screen.queryByRole('combobox')).toBeNull();
});

it('translates partial fan dispatch failures in the power controls', async () => {
  vi.mocked(request).mockResolvedValue({ modes: ['balanced', 'performance'], mode: 'balanced' });
  vi.mocked(postJson).mockResolvedValue({ mode: 'performance', fan_control: {
    status: 'failed', message: '电源计划已切换，FanControl 配置派发失败',
  } });
  function Controls() { return <PowerCard controller={usePowerControls(true)} />; }
  render(<Controls />);
  fireEvent.click(await screen.findByRole('button', { name: 'Performance' }));
  expect((await screen.findByRole('alert')).textContent).toBe('The power plan changed. FanControl couldn’t load its configuration.');
});

it('shows the actual unmatched power plan and omits unconfigured slot buttons', () => {
  render(<PowerCard controller={{ data: { name: 'Vendor Turbo', mode: null, modes: ['balanced'], vendor_managed_hint: true } }} />);
  expect(screen.getByText('Current power plan: Vendor Turbo')).toBeTruthy();
  expect(screen.getByText(/Armoury Crate or Lenovo Vantage/)).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Balanced' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Performance' })).toBeNull();
});

it('shows remote agent versions and uses the hub version in the outdated tooltip', () => {
  const deviceSettings = {
    hub: { device_id: 'hub', platform: 'macos', name: 'Local hub', online: true },
    hubVersion: '3.4.0', aliases: {}, defaultDevice: 'hub',
    devices: [
      { device_id: 'old', name: 'Older Mac', online: true, snapshot: { name: 'Older Mac' },
        agent_version: '3.3.0', agent_outdated: true },
      { device_id: 'unknown', name: 'Unknown Mac', online: true, snapshot: { name: 'Unknown Mac' },
        agent_version: null, agent_outdated: false },
    ],
  };
  render(<I18nProvider><AppearanceDialog appearance={{ preferences: {}, updates: {} }} telemetry={{}} initialCategory="system"
    deviceSettings={deviceSettings} onClose={() => {}} /></I18nProvider>);
  expect(screen.getByText('Agent v3.3.0')).toBeTruthy();
  expect(screen.getByTitle('Update Vitals to v3.4.0 on this device.').textContent).toBe('Older than hub');
  expect(screen.queryByText('Agent vnull')).toBeNull();
  expect(request.mock.calls.some(([path]) => path === '/api/control/power/plans')).toBe(false);
});
