import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import { DeckPreview } from '../src/DeckPreview.jsx';
import { timelineSegments } from '../src/AlertContext.jsx';
import { MediaCover } from '../src/ControlPage.jsx';
import { ExpensesDetails } from '../src/ExpensesWidget.jsx';
import { runPlayerTransition } from '../src/playerMotion.js';
import { setLocale } from '../src/i18n/messages.js';
import { I18nProvider } from '../src/i18n/index.jsx';

beforeEach(() => setLocale('en-US'));
afterEach(() => vi.useRealTimers());

it('holds stale audio keys, faders and preview Run for the remainder of the original deadline', async () => {
  vi.useFakeTimers();
  vi.stubGlobal('EventSource', class { close() {} });
  vi.stubGlobal('localStorage', { getItem: () => null, setItem() {} });
  const tiles = ['mute', 'volume', 'media'].map(id => ({ kind: 'action', title: id + ' key', color: 'blue', steps: [
    { action: { id, params: { step: 1, action: 'next' } }, delay_ms: 0 }] }));
  vi.stubGlobal('fetch', vi.fn(async url => {
    switch (url.pathname) {
      case '/api/deck': return Response.json({ revision: 1, device: 'mac',
        layout: { scenes: [{ id: 'main', title: 'Home', grid: '3x2', tiles }] } });
      case '/api/deck/scene/active': return Response.json({ revision: 1, target: 'mac', scene: null, generation: 'one' });
      case '/api/deck/catalog': return Response.json({ actions: [], launchers: [], plugins: [] });
      case '/api/deck/preview': return Response.json({ device: 'Studio', steps: [{ action: 'mute', name: '静音',
        destination: 'device', status: 'available', delay_ms: 0 }] });
      default: return Response.json({});
    }
  }));
  const deck = devices => <DeckPage close={() => {}} hub={{ device_id: 'hub', name: 'Hub' }}
    defaultDevice="mac" devices={devices} focus={{}} refreshDevices={() => {}} />;
  const view = render(deck([]));
  await act(async () => vi.advanceTimersByTime(1800));
  await act(async () => view.rerender(deck([{ device_id: 'mac', name: 'Studio', os: 'macos', online: true,
    last_seen: new Date().toISOString(), snapshot: { capabilities: ['scene_control_v2'], volume: { percent: 45, muted: false } } }])));
  const mute = screen.getByRole('button', { name: 'mute key' });
  const volume = screen.getByRole('button', { name: /volume key/ });
  const fader = screen.getByRole('slider', { name: 'Speaker' });
  expect([mute.disabled, volume.disabled, fader.disabled]).toEqual([true, true, true]);
  expect(screen.getByRole('button', { name: 'media key' }).disabled).toBe(false);
  await act(async () => fireEvent.contextMenu(mute));
  const run = within(screen.getByRole('dialog')).getByRole('button', { name: 'Run' });
  fireEvent.click(run);
  expect(run.disabled).toBe(true);
  expect(fetch.mock.calls.some(([url]) => url.pathname === '/api/deck/run')).toBe(false);
  act(() => vi.advanceTimersByTime(1199));
  const controls = [mute, volume, fader, run];
  expect(controls.map(control => control.disabled)).toEqual([true, true, true, true]);
  act(() => vi.advanceTimersByTime(1));
  expect(controls.map(control => control.disabled)).toEqual([false, false, false, false]);
  expect(fetch.mock.calls.filter(([url]) => url.pathname === '/api/deck/preview')).toHaveLength(1);
});

it('shows the destination of each preview step and disables an unavailable macro', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ device: 'Studio Mac', steps:
    ['hub', 'browser', 'device'].map((destination, i) => ({ name: '插件', destination, delay_ms: 0,
      status: i === 2 ? 'unavailable' : 'available' })) })));
  render(<DeckPreview selection={{ target: 'mac' }} canRun />);
  const rows = await screen.findAllByRole('listitem');
  for (const [index, name] of ['Vitals hub', 'This browser', 'Studio Mac'].entries()) {
    expect(rows[index].textContent).toContain(name);
  }
  expect(screen.getByRole('button', { name: 'Run' }).disabled).toBe(true);
});

it('keeps consecutive readings for the same battery together using collection time', () => {
  const iso = s => new Date(Date.UTC(2026, 11, 4) + s * 1000).toISOString();
  const data = { device: 'hub', live_allowed: true, metric: 'peripheral_battery', target: 'mouse', points: [], start: iso(0), end: iso(600) };
  const history = [0, 60, 60, 185].map(at => ({ timestamp: iso(590), peripherals: [
    { id: 'other', battery: 80, updated_at: iso(5) }, { id: 'mouse', battery: 10, updated_at: iso(at) }] }));
  expect(timelineSegments(data, history).map(group => group.map(p => p.at))).toEqual([
    [Date.parse(iso(0)), Date.parse(iso(60))], [Date.parse(iso(185))]]);
});

it('refreshes the forecast only for a relevant summary change and labels unknown quote dates', async () => {
  let requests = 0;
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (url.pathname !== '/api/expenses/forecast') return Response.json({ items: [] });
    requests++;
    return Response.json({ base_currency: 'CAD', total: '10.00', has_budget: true,
      month_end_remaining: String(90 - requests), missing_rates: ['JPY'], items: [
        { id: 1, date: '2026-12-10', name: 'Storage', currency: 'USD', amount: '8', estimate: '10', rate_date: null }] });
  }));
  const summary = { base_currency: 'CAD', monthly_count: 1, missing_rates: [], month_total: '10.00',
    totals_by_currency: { CAD: '10.00' }, upcoming_bills: [] };
  const ledger = data => <I18nProvider><ExpensesDetails resource={{ data, retry: vi.fn() }} /></I18nProvider>;
  const view = render(ledger(summary));
  await screen.findByText(/rate date unknown/);
  expect(screen.getByText(/Missing exchange rates: JPY/)).toBeTruthy();
  await act(async () => view.rerender(ledger({ ...summary, recent_expenses: [] })));
  expect(requests).toBe(1);
  view.rerender(ledger({ ...summary, month_total: '20.00' }));
  await waitFor(() => expect(requests).toBe(2));
});

it.each([true, false])('keeps the missing-art glyph at its card size throughout the Control flight (opening=%s)', opening => {
  const { container } = render(<><div data-player-card=""><button>Player</button><MediaCover /></div>
    <dialog><div className="modal-body"><div className="now-backdrop" /><div className="now-stage"><MediaCover /></div></div></dialog></>);
  const dialog = container.querySelector('dialog');
  const rect = size => ({ left: 0, top: 0, width: size, height: size, right: size, bottom: size });
  dialog.getBoundingClientRect = () => rect(600);
  container.querySelector('[data-player-card] .media-cover').getBoundingClientRect = () => rect(100);
  dialog.querySelector('.media-cover').getBoundingClientRect = () => rect(350);
  container.querySelectorAll('[data-cover-glyph]').forEach(glyph => { glyph.getBoundingClientRect = () => rect(35); });
  const animated = [];
  const animate = function (frames) { animated.push([this, frames]); return { cancel() {} }; };
  const undo = Element.prototype.animate;
  Element.prototype.animate = animate;
  let timeline;
  try {
    timeline = runPlayerTransition({ dialog, opener: container.querySelector('button'), origin: 'control',
      opening, reduced: false, done() {} });
    const framesFor = selector => animated.filter(([node]) => node.matches(selector)).at(-1)[1];
    const cover = framesFor('.now-flying-cover'), glyph = framesFor('[data-cover-glyph]');
    const scale = frame => Number(frame.transform.match(/scale\(([^,]+)/)[1]);
    cover.forEach((frame, i) => expect(scale(frame) * scale(glyph[i])).toBeCloseTo(1, 8));
  } finally {
    timeline?.cancel();
    if (undo) Element.prototype.animate = undo;
    else delete Element.prototype.animate;
  }
});
