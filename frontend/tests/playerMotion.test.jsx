import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import postcss from 'postcss';
import App from '../src/App.jsx';
import { PlayerOverlay } from '../src/ControlPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { t } from '../src/i18n/messages.js';
import { shouldDismiss } from '../src/playerMotion.js';

const state = vi.hoisted(() => ({
  track: { title: 'Night Train', session_id: 'session', status: 'paused', duration_seconds: 180,
    position_seconds: 12, actions: { play: true } },
  select: vi.fn(), read: vi.fn(), immersive: vi.fn(), otherSessions: [],
}));
vi.mock('../src/useMedia.js', async load => ({ ...await load(), useMedia: () => ({
  sessions: [state.track, ...state.otherSessions], current: state.track, track: state.track, select: state.select, reload: state.read,
}) }));
vi.mock('../src/useTelemetry.js', () => ({ useTelemetry: () => ({}) }));
vi.mock('../src/useAiSettings.js', () => ({ useAiSettings: () => ({}) }));
vi.mock('../src/useFocusTimer.js', () => ({ useFocusTimer: () => ({}) }));
vi.mock('../src/Clock.jsx', () => ({ HeaderClock: () => null, FocusNotice: () => null }));
vi.mock('../src/useOverviewResource.js', () => ({ default: () => ({ data: null, read: state.read, retry: state.read }) }));
vi.mock('../src/appearance.jsx', () => ({
  AppearanceFrame: ({ children }) => children,
  useAppearance: immersive => {
    state.immersive(immersive);
    return { preferences: { widgets: { host: false }, defaultDevice: 'hub', cardOrder: [], cardWidths: {} } };
  },
}));
vi.mock('../src/Launchers.jsx', () => ({ default: () => null }));
vi.mock('../src/ScratchpadPage.jsx', () => ({ default: () => null }));

const rect = (left, top, width, height) => ({ left, top, width, height, right: left + width, bottom: top + height });
const opened = dialog => waitFor(() => expect(dialog.dataset.playerPhase).toBeUndefined());
const closed = dialog => waitFor(() => expect(dialog.isConnected).toBe(false));
const view = () => screen.getByRole('tabpanel').id;

beforeEach(() => {
  state.otherSessions = [];
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({})));
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
    if (this.matches('dialog')) return rect(0, 0, 800, 600);
    if (this.matches('.music-strip')) return rect(20, 120, 760, 72);
    if (this.matches('.player-card .media-cover')) return rect(32, 280, 96, 96);
    if (this.matches('.now-stage .media-cover, .now-flying-cover')) return rect(200, 80, 250, 250);
    return rect(0, 0, 0, 0);
  });
});

async function start(origin = 'today', clickDetail = 0) {
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  if (origin === 'control') {
    fireEvent.click(within(document.querySelector('.music-strip')).getByRole('button', { name: t('控制') }));
    expect(view()).toBe('panel-control');
  }
  const opener = screen.getByRole('button', { name: origin === 'control' ? t('展开正在播放') :
    t('展开播放器：{p1}', { p1: state.track.title }) });
  fireEvent.click(opener, { detail: clickDetail });
  return { opener, dialog: screen.getByRole('dialog', { name: t('正在播放') }) };
}

it.each([
  ['today', 'pointer', 1, false],
  ['control', 'pointer', 1, true],
  ['today', 'keyboard', 0, true],
  ['control', 'keyboard', 0, false],
])('sets initial focus for a %s %s open (click detail %i, landscape %s)', async (origin, input, clickDetail, landscape) => {
  state.otherSessions = [{ session_id: 'second', player: 'Music' }];
  const matchMedia = window.matchMedia;
  vi.stubGlobal('matchMedia', query => ({ ...matchMedia(query), matches: landscape && query.includes('orientation: landscape') }));
  // jsdom lacks showModal. Exercise native autofocus and the manual focus fallback.
  const showModal = vi.fn(function () {
    this.setAttribute('open', '');
    const target = (landscape && this.querySelector('[autofocus]')) ||
      this.querySelector('select:enabled, button:enabled');
    target.focus();
  });
  const prototype = window.HTMLDialogElement.prototype;
  const original = Object.getOwnPropertyDescriptor(prototype, 'showModal');
  Object.defineProperty(prototype, 'showModal', { configurable: true, value: showModal });
  try {
    const { opener, dialog } = await start(origin, clickDetail);
    const grab = dialog.querySelector('.now-grab');
    expect(showModal).toHaveBeenCalledOnce();
    expect(dialog.classList.contains('now-phone-landscape')).toBe(landscape);
    expect(dialog.contains(document.activeElement)).toBe(true);
    const expected = input === 'pointer' ? dialog.querySelector('.modal-body') : grab;
    expect(dialog.querySelector('.now-session').hasAttribute('inert')).toBe(true);
    expect(document.activeElement).toBe(expected);
    expect(expected.closest('[inert]')).toBeNull();
    await opened(dialog);
    expect(document.activeElement).toBe(expected);
    fireEvent.keyDown(document, { key: 'Escape' });
    await closed(dialog);
    expect(document.activeElement).toBe(opener);
  } finally {
    if (original) Object.defineProperty(prototype, 'showModal', original);
    else delete prototype.showModal;
  }
});

it('gives the grab button a white keyboard ring outside landscape media queries', () => {
  const styles = postcss.parse(readFileSync('src/styles.css', 'utf8'));
  const ring = styles.nodes.find(rule => rule.selector === '.now-grab:focus-visible');
  expect(ring.nodes.find(node => node.prop === 'outline').value).toBe('2px solid #fff');
});

it.each(['today', 'control'])('opens and closes from %s and returns focus to the actual button', async origin => {
  const { opener, dialog } = await start(origin);
  expect(dialog.dataset.playerVariant).toBe(origin);
  expect(state.immersive).toHaveBeenLastCalledWith('player');
  expect(view()).toBe('panel-' + origin);
  await opened(dialog);
  const dismiss = within(dialog).getByRole('button', { name: t('关闭窗口') });
  dismiss.focus();
  fireEvent.click(dismiss);
  expect(dialog.dataset.playerVariant).toBe(origin);
  expect(dialog.dataset.playerPhase).toBe('closing');
  expect(Boolean(dialog.querySelector('.now-flying-cover'))).toBe(origin === 'control');
  expect(dialog.querySelector('.now-stage').hasAttribute('inert')).toBe(true);
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(dialog.open).toBe(true);
  expect(document.activeElement).toBe(dismiss);
  await closed(dialog);
  expect(document.activeElement).toBe(opener);
  expect(view()).toBe('panel-' + origin);
  expect(state.immersive).toHaveBeenLastCalledWith(null);
});

it('keeps the modal mounted for the fallback when navigation removes its card', async () => {
  const { dialog } = await start();
  await opened(dialog);
  fireEvent.click(document.querySelector('#tab-scratchpad'));
  expect(view()).toBe('panel-scratchpad');
  expect(dialog.dataset.playerVariant).toBe('fallback');
  expect(dialog.dataset.playerPhase).toBe('closing');
  await closed(dialog);
});

it('returns keyboard focus to the Control expand button after switching players', async () => {
  const first = state.track;
  const second = { ...first, session_id: 'second', title: 'Second player' };
  state.otherSessions = [second];
  const { rerender } = render(<I18nProvider><App /></I18nProvider>);
  try {
    fireEvent.click(within(document.querySelector('.music-strip')).getByRole('button', { name: t('控制') }));
    const opener = screen.getByRole('button', { name: t('展开正在播放') });
    opener.focus();
    fireEvent.click(opener);
    const dialog = screen.getByRole('dialog', { name: t('正在播放') });
    await opened(dialog);
    fireEvent.change(within(dialog).getByRole('combobox'), { target: { value: second.session_id } });
    expect(state.select).toHaveBeenCalledWith(second.session_id);
    state.track = second;
    state.otherSessions = [first];
    rerender(<I18nProvider><App /></I18nProvider>);
    fireEvent.keyDown(document, { key: 'Escape' });
    await closed(dialog);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: t('展开正在播放') }));
  } finally { state.track = first; }
});

it('gives the grab button its own row above the session selector in 320px portrait', async () => {
  state.otherSessions = [{ session_id: 'second', player: 'Music' }];
  const { dialog } = await start();
  await opened(dialog);
  const selector = within(dialog).getByRole('combobox', { name: t('切换播放器') });
  // jsdom has no layout engine. Apply the matching portrait rules to the rendered header.
  const styles = document.createElement('style');
  postcss.parse(readFileSync('src/styles.css', 'utf8')).walkAtRules('media', rule => {
    const width = rule.params.match(/^\(max-width: (\d+)px\) and \(orientation: portrait\)$/);
    if (width && Number(width[1]) >= 320) styles.textContent += rule.nodes.join('\n');
  });
  document.head.append(styles);
  try {
    expect(getComputedStyle(selector.closest('.modal-header')).display).toBe('grid');
    expect(getComputedStyle(selector.parentElement).display).toBe('contents');
    const grab = getComputedStyle(dialog.querySelector('.now-grab'));
    expect(grab.position).toBe('static');
    expect(grab.gridRow).toBe('1');
    expect(grab.gridColumn).toBe('1 / -1');
    fireEvent.change(selector, { target: { value: 'second' } });
    expect(state.select).toHaveBeenCalledWith('second');
    expect(dialog.open).toBe(true);
  } finally { styles.remove(); }
});

it('starts the fallback at the visible clip and layer opacities when Today disappears during opening', async () => {
  const { dialog } = await start();
  const body = dialog.querySelector('.modal-body');
  const clip = 'inset(52px 11px 170px 11px round 9px)';
  const layers = new Map([
    [body, { clipPath: clip, opacity: '1' }],
    [dialog.querySelector('.now-backdrop-home'), { opacity: '0.18' }],
    [dialog.querySelector('.now-backdrop'), { opacity: '0.82' }],
    [dialog.querySelector('.modal-header'), { opacity: '0.36' }],
    [dialog.querySelector('.now-stage'), { opacity: '0.29' }],
  ]);
  const computed = window.getComputedStyle;
  vi.spyOn(window, 'getComputedStyle').mockImplementation(node => {
    const sampled = dialog.dataset.playerPhase === 'opening' && layers.get(node);
    return sampled ? { ...sampled, transform: 'none' } : computed(node);
  });
  for (const node of layers.keys()) node.animate = vi.fn(() => ({ cancel() {} }));
  fireEvent.click(document.querySelector('#tab-scratchpad'));
  expect(dialog.dataset.playerVariant).toBe('fallback');
  const [startFrame, endFrame] = body.animate.mock.calls[0][0];
  expect(startFrame.clipPath).toBe(clip);
  expect(endFrame).toMatchObject({ clipPath: clip, opacity: 0 });
  layers.delete(body);
  for (const [node, sample] of layers) {
    expect(node.animate.mock.calls[0][0][0].opacity).toBe(sample.opacity);
  }
  await closed(dialog);
});

async function startRemote(status) {
  const lastSeen = '2026-01-01T12:00:00Z';
  const track = { ...state.track, track_id: 'track', status };
  const device = { device_id: 'mac', name: 'Mac', online: true, commands: [], last_seen: lastSeen,
    snapshot: { media: track, timestamp: lastSeen, disks: [] } };
  const receipt = { id: 'toggle-1', action: 'media_play_pause', status: 'queued' };
  const send = vi.fn(async () => Response.json(receipt));
  vi.stubGlobal('fetch', (url, options) => url.pathname === '/api/agents/mac/command'
    ? send(JSON.parse(options.body)) : Promise.resolve(Response.json({})));
  const overlay = (device, commandsReadAt) => <I18nProvider><PlayerOverlay player={{ origin: 'today', deviceId: 'mac' }}
    device={device} commandsReadAt={commandsReadAt} reload={state.read} onClose={() => {}} /></I18nProvider>;
  const { rerender } = render(overlay(device));
  const dialog = screen.getByRole('dialog');
  await opened(dialog);
  const toggle = () => dialog.querySelector('.player-primary');
  return { send, dialog, toggle, missing(startedAt) {
    rerender(overlay({ ...device, commands: [] }, startedAt));
  }, update(command, last_seen = lastSeen, media = track) {
    rerender(overlay({ ...device, commands: [{ ...receipt, ...command }], last_seen, snapshot: { ...device.snapshot, media } }));
  }, track };
}

it.each([['playing', '播放'], ['paused', '暂停']])('holds the Today toggle from %s through a newer heartbeat with cached media', async (status, label) => {
  const { send, toggle, update, track } = await startRemote(status);
  await act(async () => fireEvent.click(toggle()));
  expect(send).toHaveBeenCalledExactlyOnceWith({ action: 'media_play_pause', payload: {} });
  expect(toggle().getAttribute('aria-label')).toBe(t(label));
  const completed = '2026-01-01T12:00:02Z';
  for (const receipt of [{ status: 'queued' }, { status: 'delivered' }, { status: 'succeeded', completed_at: completed }]) {
    update(receipt);
    expect(toggle().disabled).toBe(true);
    fireEvent.click(toggle());
    expect(send).toHaveBeenCalledTimes(1);
  }
  const success = { status: 'succeeded', completed_at: completed };
  update(success, '2026-01-01T12:00:03Z');
  expect(toggle().disabled).toBe(true);
  expect(toggle().getAttribute('aria-label')).toBe(t(label));
  fireEvent.click(toggle());
  expect(send).toHaveBeenCalledTimes(1);
  update(success, '2026-01-01T12:00:04Z', { ...track, status: status === 'playing' ? 'paused' : 'playing' });
  expect(toggle().disabled).toBe(false);
  expect(toggle().getAttribute('aria-label')).toBe(t(label));
});

it('releases the Today toggle when a different track appears', async () => {
  const { toggle, update, track } = await startRemote('playing');
  await act(async () => fireEvent.click(toggle()));
  update({ status: 'succeeded' }, undefined, { ...track, track_id: 'next-track' });
  expect(toggle().disabled).toBe(false);
  expect(toggle().getAttribute('aria-label')).toBe(t('暂停'));
});

it('keeps a delivered toggle disabled after the animation expires', async () => {
  const { toggle, update, send } = await startRemote('playing');
  vi.useFakeTimers();
  try {
    await act(async () => fireEvent.click(toggle()));
    act(() => vi.advanceTimersByTime(9000));
    expect(toggle().disabled).toBe(true);
    update({ status: 'delivered' });
    fireEvent.click(toggle());
    expect(toggle().disabled).toBe(true);
    expect(send).toHaveBeenCalledTimes(1);
    update({ status: 'expired' });
    expect(toggle().disabled).toBe(false);
  } finally { vi.useRealTimers(); }
});

it('keeps the acknowledged toggle through a delayed pre-enqueue poll and releases it after a fresh omission', async () => {
  const { toggle, missing, send } = await startRemote('playing');
  vi.useFakeTimers();
  try {
    const pollStart = performance.now();
    act(() => vi.advanceTimersByTime(100));
    await act(async () => fireEvent.click(toggle()));
    missing(pollStart);
    act(() => vi.advanceTimersByTime(9000));
    fireEvent.click(toggle());
    expect(toggle().disabled).toBe(true);
    expect(send).toHaveBeenCalledTimes(1);
    missing(performance.now());
    expect(toggle().disabled).toBe(false);
  } finally { vi.useRealTimers(); }
});

it('announces a failed media command on the hub player card', async () => {
  await act(async () => render(<I18nProvider><App /></I18nProvider>));
  fireEvent.click(within(document.querySelector('.music-strip')).getByRole('button', { name: t('控制') }));
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ detail: 'Player unavailable' }, { status: 502 })));
  fireEvent.click(within(document.querySelector('.player-card')).getByRole('button', { name: t('播放') }));
  expect(await within(document.querySelector('.player-card')).findByRole('alert')).toHaveProperty('textContent', 'Player unavailable');
});

it.each([true, false])('isolates a hub command failure when the session changes (reply before switch: %s)', async early => {
  const app = () => <I18nProvider><App /></I18nProvider>;
  const { rerender } = render(app());
  fireEvent.click(within(document.querySelector('.music-strip')).getByRole('button', { name: t('控制') }));
  let reply;
  vi.stubGlobal('fetch', vi.fn(url => url.pathname === '/api/media/action'
    ? new Promise(resolve => { reply = resolve; }) : Promise.resolve(Response.json({}))));
  fireEvent.click(within(document.querySelector('.player-card')).getByRole('button', { name: t('播放') }));
  const fail = () => act(async () => reply(Response.json({ detail: 'First player failed' }, { status: 502 })));
  if (early) {
    await fail();
    expect(screen.getByRole('alert').textContent).toBe('First player failed');
  }
  const first = state.track;
  try {
    state.track = { ...first, session_id: 'second', title: 'Second player' };
    rerender(app());
    if (!early) await fail();
    const card = within(document.querySelector('.player-card'));
    expect(card.getByText('Second player')).toBeTruthy();
    expect(card.queryByRole('alert')).toBeNull();
    expect(card.getByRole('button', { name: t('播放') }).disabled).toBe(false);
  } finally { state.track = first; }
});

it('restores the reported Today playback state after eight seconds without media confirmation', async () => {
  const { toggle, update } = await startRemote('playing');
  vi.useFakeTimers();
  try {
    await act(async () => fireEvent.click(toggle()));
    act(() => vi.advanceTimersByTime(7000));
    update({ status: 'succeeded', completed_at: '2026-01-01T12:00:02Z' });
    expect(toggle().disabled).toBe(true);
    expect(toggle().getAttribute('aria-label')).toBe(t('播放'));
    act(() => vi.advanceTimersByTime(1000));
    expect(toggle().disabled).toBe(false);
    expect(toggle().getAttribute('aria-label')).toBe(t('暂停'));
  } finally { vi.useRealTimers(); }
});

it.each([['failed', '执行失败'], ['expired', '等待超时']])('reports a %s Today toggle and restores the reported playback state', async (status, label) => {
  const { dialog, toggle, update } = await startRemote('playing');
  await act(async () => fireEvent.click(toggle()));
  update({ status, message: 'Device error' });
  expect(dialog.querySelector('.now-command-feedback').textContent).toContain(t(label));
  if (status === 'failed') expect(dialog.querySelector('.now-command-feedback').textContent).toContain('Device error');
  expect(toggle().getAttribute('aria-label')).toBe(t('暂停'));
  expect(toggle().disabled).toBe(false);
});

it('falls back for an occluded card and allows Escape during the opening animation', async () => {
  const { dialog } = await start();
  Object.defineProperty(document, 'elementsFromPoint', { configurable: true, value: () => [dialog, document.querySelector('.app-header')] });
  try {
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(dialog.dataset.playerVariant).toBe('fallback');
    await closed(dialog);
  } finally { delete document.elementsFromPoint; }
});

function pointer(target, type, y, time) {
  const event = new MouseEvent(type, { bubbles: true, clientX: 150, clientY: y });
  Object.defineProperties(event, { isPrimary: { value: true }, pointerId: { value: 1 }, timeStamp: { value: time } });
  fireEvent(target, event);
}

it.each(['control', 'today'])('uses only a 150ms fade with reduced motion, including a swipe from %s', async origin => {
  const matchMedia = window.matchMedia;
  vi.stubGlobal('matchMedia', query => ({ ...matchMedia(query), matches: query === '(prefers-reduced-motion: reduce)' }));
  const { dialog } = await start(origin);
  expect(dialog.dataset.playerVariant).toBe('fade');
  await opened(dialog);
  const body = dialog.querySelector('.modal-body');
  body.animate = vi.fn(() => ({ cancel() {} }));
  const grab = dialog.querySelector('.now-grab');
  pointer(grab, 'pointerdown', 10, 100);
  pointer(grab, 'pointermove', 210, 500);
  expect(dialog.querySelector('.modal-body').style.transform).toBe('');
  pointer(grab, 'pointerup', 210, 510);
  expect(dialog.dataset.playerVariant).toBe('fade');
  expect(body.animate).toHaveBeenCalledWith([{ opacity: 1 }, { opacity: 0 }], expect.objectContaining({ duration: 150 }));
  await closed(dialog);
});

it('springs back below the threshold and starts a landscape exit at the released transform', async () => {
  const matchMedia = window.matchMedia;
  vi.stubGlobal('matchMedia', query => ({ ...matchMedia(query), matches: query.includes('orientation: landscape') }));
  const { dialog } = await start();
  await opened(dialog);
  const header = dialog.querySelector('.modal-header');
  const body = dialog.querySelector('.modal-body');
  pointer(header, 'pointerdown', 0, 100);
  pointer(header, 'pointermove', 60, 300);
  expect(body.style.transform).toBe('translateY(60px) scale(0.992)');
  pointer(header, 'pointerup', 60, 320);
  fireEvent.click(dialog.querySelector('.now-grab'), { detail: 1 });
  expect(dialog.dataset.playerPhase).toBeUndefined();
  await waitFor(() => expect(body.style.transform).toBe(''));
  const animate = vi.fn(() => ({ cancel() {} }));
  body.animate = animate;
  pointer(header, 'pointerdown', 60, 500);
  pointer(header, 'pointermove', 245, 900);
  const releaseTransform = body.style.transform;
  pointer(header, 'pointerup', 245, 910);
  expect(dialog.dataset.playerPhase).toBe('closing');
  expect(animate.mock.calls[0][0][0].transform).toBe(releaseTransform);
  expect(animate.mock.calls[0][0][1].clipPath).toBe('inset(120px 20px 408px 20px round 0px)');
  expect(shouldDismiss(35, 600, 805)).toBe(true);
  expect(shouldDismiss(35, 600, 799)).toBe(false);
  await closed(dialog);
});
