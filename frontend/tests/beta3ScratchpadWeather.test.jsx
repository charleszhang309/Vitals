import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import App from '../src/App.jsx';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import TodayPage from '../src/TodayPage.jsx';
import SetupWeatherFields, { setupWeatherPatch } from '../src/SetupWeatherFields.jsx';
import { I18nProvider, useI18n } from '../src/i18n/index.jsx';
import { setLocale } from '../src/i18n/messages.js';

const base = { pinned: false, created_at: '2026-12-01T00:00:00Z' };
const items = [
  { ...base, id: 1, kind: 'text', text: 'A note' },
  { ...base, id: 2, kind: 'file', filename: 'photo.png', mime_type: 'image/png', size_bytes: 500 },
  { ...base, id: 3, kind: 'file', filename: 'file.pdf', mime_type: 'application/pdf', size_bytes: 500 },
  { ...base, id: 4, kind: 'file', filename: 'upload.PNG', mime_type: 'application/octet-stream', size_bytes: 500 },
  { ...base, id: 5, kind: 'file', filename: 'capture.jpeg', size_bytes: 500 },
  { ...base, id: 6, kind: 'file', filename: 'report.pdf', mime_type: 'application/octet-stream', size_bytes: 500 },
];
const hub = { device_id: 'hub', name: 'Windows hub', capabilities: ['clipboard'] };
const mac = { device_id: 'mac', name: 'Studio', os: 'macos', online: true, snapshot: { name: 'Studio', capabilities: ['clipboard'] } };
const offline = { ...mac, device_id: 'offline', name: 'Offline Mac', online: false };
const unsupported = { ...mac, device_id: 'unsupported', name: 'Old Mac', snapshot: { capabilities: [] } };
let send;
let agentReport;
let hubReport;
let calendarResponse;

vi.mock('../src/useTelemetry.js', () => ({ useTelemetry: () => ({}) }));

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('localStorage', { getItem: (key) => key === 'vitals.deck.ambientMinutes' ? '2' : 'en-US', setItem: vi.fn() });
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  agentReport = [mac];
  hubReport = hub;
  calendarResponse = () => Response.json({ timezone: 'UTC', events: [] });
  send = vi.fn((target) => target === 'hub' ? Response.json({ status: 'succeeded' })
    : Response.json({ status: 'pending', command_id: 'receipt' }, { status: 202 }));
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname === '/api/scratchpad') return Response.json(items);
    if (url.pathname === '/api/agents') return Response.json({ devices: agentReport });
    if (url.pathname === '/api/system/info') return Response.json({ ...hubReport, platform: 'windows' });
    if (url.pathname === '/api/calendar/events') return calendarResponse();
    if (url.pathname === '/api/deck') return Response.json({ revision: 1,
      layout: { scenes: [{ id: 'home', title: 'Home', grid: '3x2', tiles: [] }] } });
    if (url.pathname.endsWith('/clipboard')) return send(JSON.parse(options.body).target, url.pathname);
    if (url.pathname === '/api/weather') return Response.json({ city_name: '多伦多', city_name_en: 'Toronto', status: 'live',
      data: { timezone: 'America/Toronto', current: { code: 0, temperature_c: 12 } } });
    return Response.json({});
  }));
});

afterEach(() => vi.useRealTimers());

const scratchpad = (devices = [], center = hub) => <I18nProvider><ScratchpadPage hub={center} devices={devices} /></I18nProvider>;

it('offers clipboard copy only for text and images when a computer might be capable', async () => {
  const noClipboard = { ...hub, capabilities: [] };
  const view = render(scratchpad([], noClipboard));
  await screen.findByText('A note');
  expect(screen.queryByRole('button', { name: 'Copy to computer' })).toBeNull();
  view.rerender(scratchpad([offline], noClipboard));
  expect(screen.getAllByRole('button', { name: 'Copy to computer' })).toHaveLength(4);
  view.rerender(scratchpad([mac, offline, unsupported]));
  expect(screen.getAllByRole('button', { name: 'Copy to computer' })).toHaveLength(4);
  for (const name of ['upload.PNG', 'capture.jpeg']) {
    const row = screen.getByRole('heading', { name }).closest('li');
    expect(within(row).getByRole('button', { name: 'Copy to computer' })).toBeTruthy();
  }
  const report = screen.getByRole('heading', { name: 'report.pdf' }).closest('li');
  expect(within(report).queryByRole('button', { name: 'Copy to computer' })).toBeNull();
  const image = screen.getByRole('heading', { name: 'photo.png' }).closest('li');
  fireEvent.click(within(image).getByRole('button', { name: 'Copy to computer' }));
  const choices = within(await screen.findByRole('dialog', { name: 'Copy to computer' }));
  expect(choices.getByRole('button', { name: 'Offline Mac' }).disabled).toBe(true);
  expect(choices.getByText('Offline. Wake this Mac and reopen the picker.')).toBeTruthy();
  expect(choices.queryByText('Old Mac')).toBeNull();
  fireEvent.click(choices.getByRole('button', { name: 'Windows hub' }));
  expect(await screen.findByText('Copied to Windows hub')).toBeTruthy();
  expect(send).toHaveBeenCalledWith('hub', '/api/scratchpad/2/clipboard');
});

it('reports a queued Mac copy and updates only on the matching command receipt', async () => {
  const view = render(scratchpad([mac]));
  const card = (await screen.findByText('A note')).closest('li');
  fireEvent.click(within(card).getByRole('button', { name: 'Copy to computer' }));
  const choices = within(await screen.findByRole('dialog', { name: 'Copy to computer' }));
  fireEvent.click(choices.getByRole('button', { name: 'Studio' }));
  expect(await screen.findByText('Sent to Studio')).toBeTruthy();
  view.rerender(scratchpad([{ ...mac, commands: [{ id: 'different', status: 'succeeded' }] }]));
  expect(screen.getByText('Sent to Studio')).toBeTruthy();
  view.rerender(scratchpad([{ ...mac, commands: [{ id: 'receipt', status: 'succeeded' }] }]));
  expect(screen.getByText('Copied to Studio')).toBeTruthy();
  expect(send).toHaveBeenCalledWith('mac', '/api/scratchpad/1/clipboard');
});

it.each([
  [{ ...hub, platform: 'windows' }, 'photo.HEIC', 'application/octet-stream', undefined, true],
  [{ ...hub, platform: 'windows', capabilities: [] }, 'photo.bin', 'image/heif-sequence', undefined, true],
  [{ ...hub, platform: 'windows' }, 'photo.bin', 'application/octet-stream', 'image/heic', true],
  [{ ...hub, platform: 'macos', name: 'Mac hub' }, 'photo.heif', 'image/heif', undefined, false],
])('routes HEIC clipboard items by host platform and file type', async (center, filename, mime_type, image_type, disabled) => {
  const fetchScratchpad = fetch.getMockImplementation();
  fetch.mockImplementation((url, options) => url.pathname === '/api/scratchpad'
    ? Response.json([{ ...base, id: 7, kind: 'file', filename, mime_type, image_type, size_bytes: 500 }])
    : fetchScratchpad(url, options));
  render(scratchpad([mac], center));
  const card = (await screen.findByRole('heading', { name: filename })).closest('li');
  fireEvent.click(within(card).getByRole('button', { name: 'Copy to computer' }));
  const choices = within(await screen.findByRole('dialog', { name: 'Copy to computer' }));
  expect(choices.getByRole('button', { name: center.name }).disabled).toBe(disabled);
  if (disabled) {
    expect(choices.getByRole('button', { name: center.name, description: 'Windows can’t read HEIC images. Copy to a Mac.' })).toBeTruthy();
  }
  const destination = disabled ? 'Studio' : center.name;
  fireEvent.click(choices.getByRole('button', { name: destination }));
  await screen.findByText(disabled ? 'Sent to Studio' : 'Copied to Mac hub');
  expect(send).toHaveBeenCalledWith(disabled ? 'mac' : 'hub', '/api/scratchpad/7/clipboard');
});

it.each([
  [409, '剪贴板被其他程序占用', 'Another app is using the clipboard.'],
  [409, '该设备不支持中转站剪贴板写入', 'This device does not support clipboard copies from Scratchpad.', 'Studio'],
  [413, 'payload too large', 'This item is too large to copy to a computer.'],
  [415, 'unsupported', 'This image format can’t be copied to a computer.'],
  [415, 'Windows 无法读取 HEIC 图片，请复制到 Mac', 'Windows can’t read HEIC images. Copy to a Mac.'],
])('shows localized feedback for a clipboard error %i', async (status, detail, expected, destination = 'Windows hub') => {
  send.mockReturnValue(Response.json({ detail }, { status }));
  render(scratchpad([mac]));
  const card = (await screen.findByText('A note')).closest('li');
  fireEvent.click(within(card).getByRole('button', { name: 'Copy to computer' }));
  fireEvent.click(within(await screen.findByRole('dialog', { name: 'Copy to computer' })).getByRole('button', { name: destination }));
  expect((await screen.findByRole('alert')).textContent).toBe(expected);
});

const requestsFor = (path) => fetch.mock.calls.filter(([url]) => url.pathname === path).length;

it('discovers a Mac that comes online after entering Scratchpad without a clipboard-capable hub', async () => {
  hubReport = { ...hub, capabilities: [] };
  agentReport = [{ ...mac, online: false, snapshot: { ...mac.snapshot, capabilities: [] } }];
  render(<I18nProvider><App /></I18nProvider>);
  fireEvent.click(screen.getByRole('tab', { name: 'Scratchpad' }));
  await screen.findByText('A note');
  const card = screen.getByText('A note').closest('li');
  const button = await within(card).findByRole('button', { name: 'Copy to computer' });
  const first = requestsFor('/api/agents');
  agentReport = [mac];
  fireEvent.click(button);
  const picker = within(await screen.findByRole('dialog', { name: 'Copy to computer' }));
  await vi.waitFor(() => expect(picker.getByRole('button', { name: 'Studio' }).disabled).toBe(false));
  expect(requestsFor('/api/agents')).toBe(first + 1);
});

it('refreshes Scratchpad capabilities after changing the viewed device from a remote Today host', async () => {
  vi.stubGlobal('localStorage', { getItem: (key) => key === 'pcc-appearance'
    ? JSON.stringify({ defaultDevice: 'mac' }) : 'en-US', setItem: vi.fn() });
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  const agentHeaders = () => fetch.mock.calls.filter(([url]) => url.pathname === '/api/agents')
    .map(([, options]) => options.headers.get('X-Vitals-Viewed-Device'));
  expect(agentHeaders().at(-1)).toBe('mac');
  await act(async () => fireEvent.click(screen.getByRole('tab', { name: 'Scratchpad' })));
  expect(agentHeaders().slice(-2)).toEqual(['mac', 'hub']);
});

it.each(['receipt', 'timeout'])('polls Scratchpad agents only while a copy is pending until %s', async (finish) => {
  render(<I18nProvider><App /></I18nProvider>);
  fireEvent.click(screen.getByRole('tab', { name: 'Scratchpad' }));
  const note = (await screen.findByText('A note')).closest('li');
  expect(requestsFor('/api/agents')).toBe(1);
  vi.useFakeTimers();
  await act(async () => vi.advanceTimersByTimeAsync(8_000));
  expect(requestsFor('/api/agents')).toBe(1);
  await act(async () => fireEvent.click(within(note).getByRole('button', { name: 'Copy to computer' })));
  expect(requestsFor('/api/agents')).toBe(2);
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Studio' })));
  expect(screen.getByText('Sent to Studio')).toBeTruthy();
  expect(requestsFor('/api/agents')).toBe(3);
  if (finish === 'receipt') agentReport = [{ ...mac, commands: [{ id: 'receipt', status: 'succeeded' }] }];
  await act(async () => vi.advanceTimersByTimeAsync(finish === 'receipt' ? 2500 : 15_000));
  expect(screen.getByText(finish === 'receipt' ? 'Copied to Studio' : 'Couldn’t confirm the clipboard write on Studio.')).toBeTruthy();
  const completed = requestsFor('/api/agents');
  expect(completed).toBeGreaterThan(3);
  await act(async () => vi.advanceTimersByTimeAsync(20_000));
  expect(requestsFor('/api/agents')).toBe(completed);
});

it.each([true, false])('does not start a Deck calendar poll when the Today cache is available: %s', async (cached) => {
  if (!cached) calendarResponse = () => Response.json({}, { status: 503 });
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  await act(async () => fireEvent.click(screen.getByRole('tab', { name: 'Scratchpad' })));
  expect(requestsFor('/api/calendar/events')).toBe(1);
  calendarResponse = () => Response.json({ timezone: 'UTC', events: [] });
  vi.useFakeTimers();
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Open Vitals Deck' })));
  await act(async () => vi.advanceTimersByTimeAsync(180_000));
  expect(requestsFor('/api/calendar/events')).toBe(cached ? 1 : 2);
});

it('saves both city names after editing coordinates in English settings', () => {
  const weather = { city_name: '多伦多', city_name_en: 'Toronto', latitude: 43.6, longitude: -79.4 };
  const { container } = render(<I18nProvider><form>
    <SetupWeatherFields weather={weather} timezone="America/Toronto" />
  </form></I18nProvider>);
  const form = container.querySelector('form');
  expect(form.elements.city_name.value).toBe('Toronto');
  fireEvent.change(form.elements.latitude, { target: { value: '43.7' } });
  expect(setupWeatherPatch(new FormData(form)).weather).toEqual({ ...weather, latitude: 43.7 });
  fireEvent.change(form.elements.city_name, { target: { value: 'Montréal' } });
  expect(setupWeatherPatch(new FormData(form)).weather).toEqual({ city_name: 'Montréal', latitude: 43.7, longitude: -79.4 });
});

it('updates the weather preview and open detail title when the UI language changes', async () => {
  function Overview() {
    const { setLanguage } = useI18n();
    return <>
      <button onClick={() => setLanguage('zh-CN')}>中文</button>
      <TodayPage hub={hub} media={{}} widgets={{ host: false, calendar: false }} cardWidths={{}} cardOrder={['weather']} calendar={{}} />
    </>;
  }
  const { container } = render(<I18nProvider><Overview /></I18nProvider>);
  expect(await screen.findByText(/· Toronto/)).toBeTruthy();
  fireEvent.click(within(container.querySelector('[data-widget="weather"]')).getByRole('button'));
  expect(await screen.findByRole('dialog', { name: 'Weather · Toronto' })).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: '中文', hidden: true }));
  expect(screen.getByRole('dialog', { name: '天气 · 多伦多' })).toBeTruthy();
});

it('loads Scratchpad once even when the tab opens in the background', async () => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
  try {
    await act(async () => render(scratchpad()));
    await vi.waitFor(() => expect(screen.queryByText('Loading scratchpad…') ?? screen.queryByText('正在读取中转站…')).toBeNull());
  } finally {
    delete document.hidden;
  }
});
