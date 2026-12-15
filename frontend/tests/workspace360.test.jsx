import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import App from '../src/App.jsx';
import HostSummary from '../src/HostSummary.jsx';
import TrendChart from '../src/TrendChart.jsx';
import LinePlot from '../src/LinePlot.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { languageKey, setLocale, t } from '../src/i18n/messages.js';
import { useLocalDate } from '../src/useClock.js';
import { useAiSettings } from '../src/useAiSettings.js';

const hub = { device_id: 'hub', name: 'Studio', platform: 'windows' };
const sample = { epoch: 2000, cpu: { usage_percent: 28 }, gpus: [{ usage_percent: 2 }, { usage_percent: 71 }],
  memory: { percent: 60 }, network: { download_bytes_per_sec: 500000 }, last_alerts: ['alert'] };

vi.mock('../src/useTelemetry.js', () => ({ useTelemetry: () => ({ connection: 'online', sample, history: [sample] }) }));
vi.mock('../src/useFocusTimer.js', async load => ({ ...await load(), useFocusTimer: () => ({}) }));
vi.mock('../src/useAiSettings.js', () => ({ useAiSettings: vi.fn() }));
vi.mock('../src/useMedia.js', () => ({ useMedia: () => ({}) }));
vi.mock('../src/LinePlot.jsx', async load => ({ ...await load(), default: vi.fn(() => null) }));

beforeEach(() => {
  setLocale('en-US');
  vi.mocked(useAiSettings).mockReturnValue({});
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (url.pathname === '/api/scratchpad') return Response.json([
      { id: 1, kind: 'text', text: 'a recipe', pinned: true },
      { id: 2, kind: 'file', filename: 'recipe.pdf', size_bytes: 100 },
    ]);
    if (url.pathname === '/api/ai/usage') return Response.json({});
    if (url.pathname === '/api/system/info') return Response.json(hub);
    if (url.pathname === '/api/calendar/events') return Response.json({ events: [] });
    return Response.json({}, { status: 503 });
  }));
});

it('renders real local history, peak GPU, rates and disconnected status, without reusing history for agents', () => {
  const onOpen = vi.fn();
  const telemetry = { sample, connection: 'offline', history: [{ ...sample, epoch: 1000 }, sample] };
  const view = render(<HostSummary hub={hub} telemetry={telemetry} onOpen={onOpen} />);
  const panel = screen.getByRole('button');
  expect(panel.textContent).toContain('71 %');
  expect(panel.textContent).toContain('4 Mbps');
  expect(panel.textContent).toContain(t('连接中断'));
  expect(panel.textContent).toContain(t('最后收到'));
  expect(panel.querySelectorAll('polyline')).toHaveLength(3);
  fireEvent.click(panel);
  expect(onOpen).toHaveBeenCalledOnce();
  view.rerender(<HostSummary hub={hub} telemetry={telemetry} waiting />);
  expect(panel.disabled).toBe(true);
  expect(panel.textContent).not.toContain('71 %');
  view.rerender(<HostSummary hub={hub} telemetry={telemetry}
    device={{ name: 'Laptop', os: 'macos', online: false, snapshot: { battery: { percent: 44 } } }} />);
  expect(panel.querySelector('polyline')).toBeNull();
  expect(panel.textContent).toContain('44 %');
  expect(panel.textContent).not.toContain('28 %');
  expect(panel.textContent).toContain(t('已休眠或离线'));
  expect(panel.disabled).toBe(true);
  expect(panel.textContent).not.toContain(t('硬件监控'));
  fireEvent.click(panel);
  expect(onOpen).toHaveBeenCalledOnce();
});

it('limits sparklines to the most recent run and describes its direction', () => {
  const history = [
    { ...sample, epoch: 1000, sampling_interval_seconds: 1, cpu: { usage_percent: 90 } },
    { ...sample, epoch: 3501, sampling_interval_seconds: 1, cpu: { usage_percent: 10 } },
    { ...sample, epoch: 6001, sampling_interval_seconds: 1 },
  ];
  const { container } = render(<HostSummary hub={hub} telemetry={{ sample, history, connection: 'online' }} />);
  const cpu = within(screen.getByText('CPU').parentElement);
  expect(cpu.getByText('Recent trend rising')).toBeTruthy();
  expect(container.querySelector('polyline').getAttribute('points').split(' ')).toHaveLength(2);
});

it('breaks the Monitor chart only above 2.5 times the advertised interval', () => {
  const history = [1000, 3500, 6001].map(epoch => ({ ...sample, epoch, sampling_interval_seconds: 1 }));
  render(<TrendChart history={history} mode="usage" />);
  const { series } = vi.mocked(LinePlot).mock.lastCall[0].options;
  expect(series[0].data).toEqual([[1000, 28], [3500, 28], [4750.5, null], [6001, 28]]);
  expect(series.every(line => !line.connectNulls)).toBe(true);
});

it.each([375, 768, 1280].flatMap(width => ['zh-CN', 'en-US'].map(locale => [width, locale])))(
  'navigates to a visible card from the keyboard at %ipx in %s', async (width, locale) => {
    vi.stubGlobal('innerWidth', width);
    setLocale(locale);
    localStorage.setItem(languageKey, locale);
    await act(async () => render(<I18nProvider><App /></I18nProvider>));
    expect(document.querySelector('[data-widget="weather"]').dataset.width).toBe('wide');
    expect(document.querySelector('[data-widget="calendar"]').dataset.width).toBe('wide');
    fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    const field = screen.getByRole('combobox', { name: t('搜索页面、卡片或设置') });
    expect(document.activeElement).toBe(field);
    expect(screen.queryByRole('option', { name: new RegExp(t('外设电量')) })).toBeNull();
    fireEvent.keyDown(field, { key: 'ArrowUp' });
    expect(field.getAttribute('aria-activedescendant')).toBe('jump-system');
    fireEvent.change(field, { target: { value: t('天气') } });
    fireEvent.keyDown(field, { key: 'Enter' });
    expect(await screen.findByRole('dialog', { name: t('天气') })).toBeTruthy();
  });

it('restores focus to the Quick Jump button after opening a card when the click did not focus the button', async () => {
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  const scratchpad = screen.getByRole('tab', { name: t('中转站') });
  fireEvent.click(scratchpad);
  screen.getByLabelText(t('中转文字')).focus();
  const opener = screen.getByRole('button', { name: t('快速跳转') });
  fireEvent.click(opener);
  const field = screen.getByRole('combobox');
  fireEvent.change(field, { target: { value: t('天气') } });
  fireEvent.keyDown(field, { key: 'Enter' });
  const weather = await screen.findByRole('dialog', { name: t('天气') });
  fireEvent.click(within(weather).getByRole('button', { name: t('关闭窗口') }));
  expect(document.activeElement).toBe(opener);
});

it('ignores IME Enter and Escape and releases the modal before the next nav click', async () => {
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  fireEvent.click(screen.getByRole('button', { name: t('快速跳转') }));
  const dialog = screen.getByRole('dialog');
  const field = within(dialog).getByRole('combobox');
  for (const ime of [{ isComposing: true }, { keyCode: 229 }]) {
    fireEvent.keyDown(field, { key: 'Enter', ...ime });
    fireEvent.keyDown(field, { key: 'Escape', ...ime });
    expect(dialog.open).toBe(true);
  }
  fireEvent.keyDown(field, { key: 'Escape' });
  expect(dialog.open).toBe(false);
  expect(dialog.hasAttribute('inert')).toBe(true);
  const scratchpad = screen.getByRole('tab', { name: t('中转站') });
  fireEvent.click(scratchpad);
  expect(scratchpad.getAttribute('aria-selected')).toBe('true');
});

it('updates the date at local midnight and on visibility return', () => {
  vi.useFakeTimers();
  try {
    vi.setSystemTime(new Date(2026, 11, 14, 23, 57));
    const { result, unmount } = renderHook(() => useLocalDate());
    expect(result.current).toBe(+new Date(2026, 11, 14));
    expect(vi.getTimerCount()).toBe(1);
    act(() => vi.advanceTimersByTime(120_000));
    expect(result.current).toBe(+new Date(2026, 11, 14));
    act(() => vi.advanceTimersByTime(60_000));
    expect(result.current).toBe(+new Date(2026, 11, 15));
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    fireEvent(document, new Event('visibilitychange'));
    expect(vi.getTimerCount()).toBe(0);
    vi.setSystemTime(new Date(2026, 11, 16, 9));
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    fireEvent(document, new Event('visibilitychange'));
    expect(result.current).toBe(+new Date(2026, 11, 16));
    unmount();
  } finally {
    vi.useRealTimers();
  }
});

it('keeps existing widths and edits layout from the overview without changing account settings', async () => {
  localStorage.setItem('pcc-appearance', JSON.stringify({ cardWidths: {}, widgets: { calendar: false } }));
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  expect(document.querySelector('[data-widget="weather"]').dataset.width).toBe('standard');
  expect(document.querySelector('[data-widget="calendar"]')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: t('编辑布局') }));
  const layout = screen.getByRole('dialog', { name: t('编辑布局') });
  fireEvent.click(within(layout).getByRole('button', { name: t('恢复默认布局') }));
  expect(document.querySelector('[data-widget="weather"]').dataset.width).toBe('wide');
  expect(document.querySelector('[data-widget="calendar"]')).toBeNull();
  expect(JSON.parse(localStorage.getItem('pcc-appearance')).cardWidths).toEqual({ weather: 'wide', calendar: 'wide' });
});

it('combines categories with search, leaves text shortcuts alone and keeps a draft through a jump', async () => {
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  fireEvent.click(screen.getByRole('tab', { name: t('中转站') }));
  const field = await screen.findByRole('searchbox');
  fireEvent.change(field, { target: { value: 'recipe' } });
  const filters = within(screen.getByRole('group', { name: t('筛选中转记录') }));
  fireEvent.click(filters.getByText(t('文件')));
  await waitFor(() => expect(screen.queryByText('a recipe')).toBeNull());
  expect(screen.getByText('recipe.pdf')).toBeTruthy();
  fireEvent.click(filters.getByText(t('已固定')));
  fireEvent.change(field, { target: { value: 'pdf' } });
  fireEvent.click(screen.getByRole('button', { name: t('清除筛选') }));
  expect(field.value).toBe('');
  const editor = screen.getByLabelText(t('中转文字'));
  fireEvent.change(editor, { target: { value: 'unsaved' } });
  fireEvent.keyDown(editor, { key: 'k', metaKey: true });
  expect(screen.queryByRole('dialog')).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: t('快速跳转') }));
  fireEvent.click(screen.getByRole('option', { name: t('今日概览') }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  fireEvent.click(screen.getByRole('tab', { name: t('中转站') }));
  expect(screen.getByLabelText(t('中转文字')).value).toBe('unsaved');
});

it.each([
  ['/cmd test', true, false],
  ['/ai test', false, false],
  ['/ai test', true, true],
])('settles the %s draft across navigation (success %s, return while pending %s)', async (draft, success, returnEarly) => {
  vi.mocked(useAiSettings).mockReturnValue({ settings: { enabled: true, configured: true } });
  let respond;
  const pending = new Promise(resolve => { respond = resolve; });
  const fetchDefault = fetch.getMockImplementation();
  const post = vi.fn(() => pending);
  fetch.mockImplementation((url, options) => url.pathname === '/api/ai/command' ? post(options) : fetchDefault(url, options));
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  const scratchpad = screen.getByRole('tab', { name: t('中转站') });
  fireEvent.click(scratchpad);
  const editor = screen.getByLabelText(t('中转文字'));
  fireEvent.change(editor, { target: { value: draft } });
  fireEvent.submit(editor.closest('form'));
  expect(post).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('tab', { name: t('今日概览') }));
  expect(editor.isConnected).toBe(false);
  if (returnEarly) {
    fireEvent.click(scratchpad);
    const newEditor = screen.getByLabelText(t('中转文字'));
    expect(screen.getByRole('button', { name: t('执行指令') }).disabled).toBe(true);
    fireEvent.submit(newEditor.closest('form'));
    expect(post).toHaveBeenCalledOnce();
  }
  await act(async () => respond(Response.json({}, { status: success ? 200 : 503 })));
  if (!returnEarly) fireEvent.click(scratchpad);
  expect(screen.getByLabelText(t('中转文字')).value).toBe(success ? '' : draft);
});
