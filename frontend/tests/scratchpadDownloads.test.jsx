import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { languageKey, setLocale } from '../src/i18n/messages.js';

const item = {
  id: 7, kind: 'file', filename: 'IMG_1496.jpeg', mime_type: 'image/jpeg', size_bytes: 5,
  created_at: '2026-12-05T00:00:00Z', incoming: [{ id: 11, sender: 'mac' }],
};
const path = '/api/scratchpad/files/7?download=true';
const attachment = () => new Response('image', { headers: { 'Content-Type': 'application/octet-stream' } });
let fileResponse;
let entry;
let openWindow;

beforeEach(() => {
  localStorage.setItem(languageKey, 'en-US');
  setLocale('en-US');
  entry = item;
  fileResponse = vi.fn(attachment);
  openWindow = vi.spyOn(window, 'open').mockReturnValue(null);
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    if (url.pathname === '/api/scratchpad') return Response.json([entry]);
    if (url.pathname === '/api/scratchpad/files/7' && url.search === '?download=true') return fileResponse();
    return Response.json({});
  }));
});

function useBrowser(userAgent, { standalone, share, canShare, platform, maxTouchPoints } = {}) {
  vi.stubGlobal('navigator', {
    userAgent, standalone, platform, maxTouchPoints, language: 'en-US', languages: ['en-US'],
    share, canShare,
  });
}

function showScratchpad() {
  render(<I18nProvider><ScratchpadPage directHost /></I18nProvider>);
}

it('prepares a named image for iPhone share without navigating and marks the receipt opened', async () => {
  entry = { ...item, mime_type: 'application/octet-stream' };
  const share = vi.fn().mockResolvedValue(undefined);
  const canShare = vi.fn(({ files }) => files[0] instanceof File);
  useBrowser('iPhone', { standalone: true, share, canShare });
  let finishFetch;
  fileResponse.mockReturnValue(new Promise((resolve) => { finishFetch = resolve; }));
  showScratchpad();
  const download = await screen.findByLabelText('Download IMG_1496.jpeg');
  const location = window.location.href;
  const prevented = !fireEvent.click(download);
  expect(prevented || download.tagName === 'BUTTON').toBe(true);
  const preparing = screen.getByRole('button', { name: 'Preparing file…' });
  expect(preparing.disabled).toBe(true);
  expect(share).not.toHaveBeenCalled();
  expect(fetch).toHaveBeenCalledWith(new URL(path, window.location.href),
    expect.objectContaining({ credentials: 'same-origin' }));
  expect(fetch).toHaveBeenCalledWith(expect.objectContaining({ pathname: '/api/scratchpad/7/deliveries/open' }),
    expect.objectContaining({ method: 'POST', body: '{"ids":[11]}' }));

  await act(async () => finishFetch(attachment()));
  const [file] = share.mock.calls[0][0].files;
  expect(file).toBeInstanceOf(File);
  expect(file).toMatchObject({ name: item.filename, type: 'image/jpeg', size: 5 });
  expect(canShare).toHaveBeenCalledWith({ files: [file] });
  expect(openWindow).not.toHaveBeenCalled();
  expect(window.location.href).toBe(location);
});

it('retries from the image viewer with the same file on the Save tap', async () => {
  const share = vi.fn().mockRejectedValueOnce(new DOMException('Activation expired', 'NotAllowedError'))
    .mockResolvedValueOnce(undefined);
  useBrowser('iPhone', { share, canShare: () => true });
  showScratchpad();
  fireEvent.click(await screen.findByRole('button', { name: 'Preview IMG_1496.jpeg' }));
  const dialog = within(await screen.findByRole('dialog', { name: item.filename }));
  fireEvent.click(dialog.getByLabelText('Download image'));
  const save = await dialog.findByRole('button', { name: 'Save' });
  const firstShare = share.mock.calls[0][0];
  fireEvent.click(save);
  expect(share).toHaveBeenCalledTimes(2);
  expect(share.mock.calls[1][0].files[0]).toBe(firstShare.files[0]);
  expect(fileResponse).toHaveBeenCalledOnce();
  expect(openWindow).not.toHaveBeenCalled();
  await waitFor(() => expect(dialog.queryByRole('button', { name: 'Save' })).toBeNull());
});

it('intercepts the document preview download and uses the specific response Content-Type', async () => {
  entry = { ...item, filename: 'scan.pdf', mime_type: 'application/pdf' };
  fileResponse.mockReturnValue(new Response('scan', { headers: { 'Content-Type': 'image/png' } }));
  const share = vi.fn().mockRejectedValueOnce(new DOMException('Activation expired', 'NotAllowedError'))
    .mockResolvedValueOnce(undefined);
  useBrowser('Mozilla/5.0 (Macintosh)', { platform: 'MacIntel', maxTouchPoints: 5, share, canShare: () => true });
  showScratchpad();
  fireEvent.click(await screen.findByRole('button', { name: 'Preview scan.pdf' }));
  const dialog = within(await screen.findByRole('dialog', { name: 'scan.pdf' }));
  const download = dialog.getByText('Download file').closest('a, button');
  const prevented = !fireEvent.click(download);
  expect(prevented || download.tagName === 'BUTTON').toBe(true);
  const save = await dialog.findByRole('button', { name: 'Save' });
  expect(share.mock.calls[0][0].files[0]).toMatchObject({ name: 'scan.pdf', type: 'image/png' });
  fireEvent.click(save);
  expect(share).toHaveBeenCalledTimes(2);
  await act(async () => {});
});

it.each([undefined, () => false])('opens a separate context from standalone iOS when file sharing is unavailable', async (canShare) => {
  useBrowser('iPhone', { standalone: true, share: vi.fn(), canShare });
  showScratchpad();
  const download = await screen.findByLabelText('Download IMG_1496.jpeg');
  const prevented = !fireEvent.click(download);
  expect(prevented || download.tagName === 'BUTTON').toBe(true);
  expect(openWindow).toHaveBeenCalledWith(new URL(path, window.location.href).href, '_blank', 'noopener');
  expect(fileResponse).not.toHaveBeenCalled();
});

it('opens an unsupported prepared file in a separate context on a fresh tap', async () => {
  const share = vi.fn();
  useBrowser('iPhone', { standalone: true, share, canShare: ({ files }) => files[0].size === 0 });
  showScratchpad();
  fireEvent.click(await screen.findByRole('button', { name: 'Download IMG_1496.jpeg' }));
  const save = await screen.findByRole('button', { name: 'Save' });
  expect(openWindow).not.toHaveBeenCalled();
  fireEvent.click(save);
  expect(openWindow).toHaveBeenCalledWith(new URL(path, window.location.href).href, '_blank', 'noopener');
  expect(share).not.toHaveBeenCalled();
});

it.each(['desktop', 'Android', 'Tauri'])('preserves native anchor downloads on %s even when canShare is available', async (client) => {
  const share = vi.fn();
  useBrowser(client === 'Tauri' ? 'iPhone' : client, { share, canShare: () => true });
  if (client === 'Tauri') vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn().mockResolvedValue({}) } });
  showScratchpad();
  const download = await screen.findByRole('link', { name: 'Download IMG_1496.jpeg' });
  expect(download.tagName).toBe('A');
  expect(download.getAttribute('href')).toBe(new URL(path, window.location.href).href);
  expect(download.hasAttribute('download')).toBe(true);
  // Suppress jsdom navigation after the React handler, recording its decision first.
  const browserClick = vi.fn((event) => {
    expect(event.defaultPrevented).toBe(false);
    event.preventDefault();
  });
  document.addEventListener('click', browserClick, { once: true });
  fireEvent.click(download);
  expect(browserClick).toHaveBeenCalledOnce();
  expect(share).not.toHaveBeenCalled();
  expect(fileResponse).not.toHaveBeenCalled();
  await act(async () => {});
});

it.each([
  ['AbortError', false],
  ['DataError', true],
])('uses Scratchpad feedback only for an actionable share error (%s)', async (name, showError) => {
  const share = vi.fn().mockRejectedValue(new DOMException('Share failed', name));
  useBrowser('iPhone', { standalone: true, share, canShare: () => true });
  showScratchpad();
  const download = await screen.findByLabelText('Download IMG_1496.jpeg');
  await act(async () => fireEvent.click(download));
  expect(share).toHaveBeenCalledOnce();
  expect(screen.queryByRole('alert')?.textContent).toBe(showError ? 'Download failed: IMG_1496.jpeg' : undefined);
  expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
});
