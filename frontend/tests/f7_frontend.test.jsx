import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import AiChat from '../src/AiChat.jsx';
import AlertHistory from '../src/AlertHistory.jsx';
import { ExpensesDetails } from '../src/ExpensesWidget.jsx';
import { GlassEffectProvider, GlassEffectSetting } from '../src/glassEffect.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale, t, translate } from '../src/i18n/messages.js';
import SamplingModeSettings from '../src/SamplingModeSettings.jsx';
import SetupWizard from '../src/SetupWizard.jsx';
import useOverviewResource from '../src/useOverviewResource.js';

const button = name => screen.getByRole('button', { name });
const change = (input, value) => fireEvent.change(input, { target: { value } });
const failure = () => Response.json({ detail: 'Unavailable' }, { status: 503 });
const stream = events => new Response(events, { headers: { 'Content-Type': 'text/event-stream' } });

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('fetch', vi.fn());
});

async function sendPrompt() {
  render(<AiChat settings={{ configured: true }} />);
  await screen.findByText(t('总结今日状态'));
  const input = screen.getByRole('textbox');
  change(input, 'first');
  fireEvent.click(button('Send'));
  return input;
}

it.each(['next draft', ''])('restores a failed prompt only when the next draft is empty (%s)', async draft => {
  let finish;
  fetch.mockResolvedValueOnce(Response.json([])).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  const input = await sendPrompt();
  if (draft) change(input, draft);
  await act(async () => finish(stream('event: error\ndata: {"message":"Generation failed"}\n\n')));
  expect(screen.getByRole('alert').textContent).toBe('Generation failed');
  expect(input.value).toBe(draft || 'first');
});

it('keeps a saved reply through a failed history refresh and a subsequent send', async () => {
  fetch.mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(stream('event: delta\ndata: {"text":"Saved answer"}\n\nevent: done\ndata: {"message_id":2}\n\n'))
    .mockResolvedValueOnce(failure())
    .mockResolvedValueOnce(failure());
  const input = await sendPrompt();
  expect((await screen.findByRole('alert')).textContent).toMatch(/Reply saved/);
  expect(input.value).toBe('');
  expect(screen.getByText('Saved answer')).toBeTruthy();
  expect(screen.queryByText(t('回复未完整保存'))).toBeNull();
  change(input, 'second');
  fireEvent.click(button('Send'));
  await screen.findByText('Unavailable');
  expect(screen.getByText('Saved answer')).toBeTruthy();
});

it('points unconfigured chat and the settings hint to the host API key field', async () => {
  fetch.mockResolvedValueOnce(Response.json([]));
  await act(async () => render(<AiChat settings={{ configured: false }} />));
  const hint = screen.getByText(/Host configuration → AI assistant/);
  expect(hint.textContent).toBe(t('请在服务器 config.json 中配置 ai.api_key'));
  expect(translate('zh-CN', '请在服务器 config.json 中配置 ai.api_key')).toContain('主机配置 → AI 助手');
});

it('defers one forecast refresh while hidden, without loading on subsequent visibility changes', async () => {
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  fetch.mockResolvedValueOnce(Response.json('initial')).mockResolvedValueOnce(Response.json('fresh'));
  const { result } = renderHook(() => useOverviewResource('/api/expenses/forecast', null));
  await waitFor(() => expect(result.current.data).toBe('initial'));
  hidden.mockReturnValue(true);
  act(() => result.current.retry());
  act(() => result.current.retry());
  expect(fetch).toHaveBeenCalledTimes(1);
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  await waitFor(() => expect(result.current.data).toBe('fresh'));
  fireEvent(document, new Event('visibilitychange'));
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('coalesces explicit hidden reads with polling disabled and drops them on unmount', async () => {
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  fetch.mockResolvedValueOnce(Response.json('fresh'));
  const { result, unmount } = renderHook(() => useOverviewResource('/once', null, false));
  result.current.read();
  result.current.read();
  expect(fetch).not.toHaveBeenCalled();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  await waitFor(() => expect(result.current.data).toBe('fresh'));
  hidden.mockReturnValue(true);
  result.current.read();
  unmount();
  hidden.mockReturnValue(false);
  fireEvent(document, new Event('visibilitychange'));
  expect(fetch).toHaveBeenCalledTimes(1);
});

it('explains viewer mode and blocks all wizard dismissal until automatic Serve setup settles', async () => {
  const onClose = vi.fn();
  let finish;
  fetch.mockImplementation(async url => {
    if (url.pathname === '/api/setup/wizard') return Response.json({ timezone: 'UTC', weather: {
      city_name: 'Toronto', latitude: 43, longitude: -79,
    } });
    if (url.pathname === '/api/setup/tailscale') return Response.json({ installed: true, logged_in: true, dns_name: 'hub.example' });
    if (url.pathname === '/api/setup/tailscale/serve') return new Promise(resolve => { finish = resolve; });
    return Response.json({ has_token: true });
  });
  render(<I18nProvider><SetupWizard desktop={{ mode: 'hub' }} onClose={onClose} /></I18nProvider>);
  expect(screen.getByText(/Windows acts as a dashboard viewer only/)).toBeTruthy();
  fireEvent.click(button('Next'));
  await screen.findByText(t('仅保存时区'));
  fireEvent.click(button('Auto Setup'));
  await waitFor(() => expect(finish).toBeTypeOf('function'));
  fireEvent.click(button(t('关闭窗口')));
  fireEvent.keyDown(document, { key: 'Escape' });
  fireEvent.click(screen.getByRole('dialog'));
  expect(onClose).not.toHaveBeenCalled();
  expect(button('Next').disabled).toBe(true);
  await act(async () => finish(Response.json({ installed: true, logged_in: true, serve_enabled: true })));
  fireEvent.click(button(t('关闭窗口')));
  expect(onClose).toHaveBeenCalledTimes(1);
});

it('re-enables sampling choices on a successful retry of the initial read', async () => {
  fetch.mockResolvedValueOnce(failure()).mockResolvedValueOnce(Response.json({ mode: 'realtime' }));
  render(<SamplingModeSettings />);
  await screen.findByRole('alert');
  expect(button('Live').disabled).toBe(true);
  fireEvent.click(button('Retry'));
  await waitFor(() => expect(button('Live').disabled).toBe(false));
  expect(button('Live').getAttribute('aria-pressed')).toBe('true');
  expect(screen.queryByRole('alert')).toBeNull();
});

it('labels transaction input with the browser time zone independently of the hub', async () => {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  fetch.mockImplementation(async () => Response.json({
    items: [], base_currency: 'CAD', total: '0', time_zone: zone === 'UTC' ? 'Asia/Tokyo' : 'UTC',
  }));
  render(<I18nProvider><ExpensesDetails resource={{ retry: vi.fn() }} /></I18nProvider>);
  fireEvent.click(await screen.findByRole('button', { name: 'Add Receipt' }));
  expect(screen.getByLabelText(`Transaction date and time (local time zone: ${zone})`).type).toBe('datetime-local');
});

it('throttles automatic alert refreshes, permits immediate retry and disables clearing empty history', async () => {
  fetch.mockResolvedValueOnce(failure()).mockResolvedValueOnce(Response.json({ items: [] }));
  const view = render(<AlertHistory refreshSignal={1} />);
  await screen.findByRole('alert');
  view.rerender(<AlertHistory refreshSignal={2} />);
  fireEvent(document, new Event('visibilitychange'));
  expect(fetch).toHaveBeenCalledTimes(1);
  fireEvent.click(button('Retry'));
  await screen.findByText(t('最近 7 天没有告警'));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(button('Clear').disabled).toBe(true);
});

it.each([['en-US', /wallpaper.*Liquid Glass/], ['zh-CN', /设置壁纸.*液态玻璃/]])(
  'describes both requirements for card refraction in %s', (locale, description) => {
    setLocale(locale);
    render(<GlassEffectProvider effect="classic"><GlassEffectSetting /></GlassEffectProvider>);
    expect(screen.getByRole('group', { description })).toBeTruthy();
  });

it('translates both calendar preview and write-rejection messages', () => {
  expect(t('备注仅供预览，请在原日历中编辑。')).toMatch(/preview.*original calendar/i);
  expect(t('无法保存备注，请在原日历中编辑。')).toMatch(/save.*original calendar/i);
});
