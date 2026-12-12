import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { AppearanceDialog, AppearanceFrame, useAppearance } from '../src/appearance.jsx';
import { NowPlaying } from '../src/ControlPage.jsx';
import DeckProfiles from '../src/DeckProfiles.jsx';
import DeckTouchStrip from '../src/DeckTouchStrip.jsx';
import { GlassEffectProvider, useCardRefractiveGlass } from '../src/glassEffect.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale, t } from '../src/i18n/messages.js';

const loadGlass = vi.hoisted(() => vi.fn());
vi.mock('../src/GlisseGlass.jsx', () => {
  loadGlass();
  return { default: (props) => <div data-testid="glisse" {...props} /> };
});

const track = {
  title: 'Song', artist: 'Artist', status: 'paused', session_id: 'music', artwork_version: 'art',
  position_seconds: 12, duration_seconds: 100, actions: { previous: true, play: true, next: true },
};
const hub = { name: 'Hub', device_id: 'hub' };

beforeEach(() => {
  setLocale('en-US');
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({})));
});

it('skips reduced-effects queries and visibility subscriptions for ineligible cards', () => {
  const media = vi.spyOn(window, 'matchMedia');
  const listen = vi.spyOn(document, 'addEventListener');
  function Cards() {
    useCardRefractiveGlass(true);
    return null;
  }
  const view = (effect, cardBackdrop) => <GlassEffectProvider effect={effect} cardBackdrop={cardBackdrop}>
    <Cards />
  </GlassEffectProvider>;
  const { rerender } = render(view('classic', {}));
  rerender(view('refractive', null));
  expect(media).not.toHaveBeenCalled();
  expect(listen).not.toHaveBeenCalledWith('visibilitychange', expect.any(Function));
});

it('does not rewrite the theme when the player opens and closes', () => {
  function Frame({ immersive }) {
    useAppearance(immersive, null, true);
    return null;
  }
  const { rerender } = render(<Frame />);
  const changes = new MutationObserver(() => {});
  changes.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  rerender(<Frame immersive="player" />);
  expect(document.documentElement.dataset.immersiveOpen).toBe('player');
  rerender(<Frame />);
  expect(changes.takeRecords()).toHaveLength(0);
  changes.disconnect();
});

it('keeps the full-screen player in Classic and loads glass only for the Deck touch strip', async () => {
  const queue = vi.fn();
  const flush = vi.fn();
  const present = (effect, showDeck = false) => <GlassEffectProvider effect={effect}>
    <NowPlaying media={{ track, sessions: [track] }} sound={{ available: true, percent: 35, queue, flush }} />
    {showDeck && <DeckTouchStrip deviceId="hub" target={hub} track={track} faders={{ values: {} }} />}
  </GlassEffectProvider>;
  const { rerender } = render(present('classic'));
  const player = screen.getByRole('dialog', { name: t('正在播放') });
  const volume = within(player).getByRole('slider', { name: t('系统主音量') });
  const classicControls = player.querySelector('.now-transport').outerHTML;
  expect(player.querySelectorAll('.player-actions > button')).toHaveLength(3);
  expect(player.querySelector('.now-progress > .progress')).toBeTruthy();
  expect(volume.parentElement.className).toBe('volume-controls');

  await act(async () => rerender(present('refractive')));
  expect(loadGlass).not.toHaveBeenCalled();

  rerender(present('refractive', true));
  await waitFor(() => expect(screen.getAllByTestId('glisse')).toHaveLength(3));
  expect(player.querySelector('.now-glass-control, .now-glass-layer, [data-glisse-backdrop]')).toBeNull();
  expect(within(player).queryAllByTestId('glisse')).toHaveLength(0);
  expect(player.querySelector('.now-transport').outerHTML).toBe(classicControls);
  expect(within(player).getByRole('progressbar', { name: t('播放进度') }).getAttribute('aria-valuenow')).toBe('12');
  expect(within(player).getByRole('slider', { name: t('系统主音量') })).toBe(volume);
  fireEvent.change(volume, { target: { value: '45' } });
  fireEvent.pointerUp(volume);
  expect(queue).toHaveBeenCalledWith({ percent: 45 });
  expect(flush).toHaveBeenCalledOnce();

  for (const panel of ['.deck-fader', '.deck-strip-media']) {
    const layers = document.querySelectorAll(`${panel} > [data-testid="glisse"]`);
    expect(layers).toHaveLength(panel === '.deck-fader' ? 2 : 1);
  }
  rerender(present('classic', true));
  expect(screen.queryAllByTestId('glisse')).toHaveLength(0);
});

it('keeps phone landscape controls plain and unmounts Deck glass when the document is hidden', async () => {
  const matchMedia = window.matchMedia;
  vi.stubGlobal('matchMedia', (query) => query.includes('orientation: landscape')
    ? { ...matchMedia(query), matches: true } : matchMedia(query));
  render(<GlassEffectProvider effect="refractive">
    <NowPlaying media={{ track, sessions: [track] }} sound={{ available: true, percent: 35 }} />
    <DeckTouchStrip deviceId="hub" target={hub} track={track} faders={{ values: {} }} />
  </GlassEffectProvider>);
  const player = screen.getByRole('dialog', { name: t('正在播放') });
  expect(player.classList.contains('now-phone-landscape')).toBe(true);
  await waitFor(() => expect(screen.getAllByTestId('glisse')).toHaveLength(3));
  expect(player.querySelector('.now-glass-control, .now-glass-layer, [data-glisse-backdrop]')).toBeNull();
  expect(player.querySelectorAll('.now-phone-controls .player-actions > button')).toHaveLength(3);
  expect(player.querySelector('.now-phone-controls .volume-controls > .media-range')).toBeTruthy();
  expect(player.querySelector('.now-phone-controls .now-progress > .progress')).toBeTruthy();

  vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  expect(screen.queryAllByTestId('glisse')).toHaveLength(0);
  expect(within(player).getByRole('slider', { name: t('系统主音量') })).toBeTruthy();
});

it.each(['prefers-reduced-motion', 'prefers-reduced-transparency'])('uses classic for %s', async (preference) => {
  const matchMedia = window.matchMedia;
  vi.stubGlobal('matchMedia', (query) => ({ ...matchMedia(query), matches: query.includes(`${preference}: reduce`) }));
  await act(async () => render(<GlassEffectProvider effect="refractive">
    <DeckTouchStrip deviceId="hub" target={hub} faders={{ values: {} }} />
  </GlassEffectProvider>));
  expect(screen.queryAllByTestId('glisse')).toHaveLength(0);
  expect(screen.getByRole('slider', { name: t('扬声器') })).toBeTruthy();
});

it('shares the device preference between Personalization and Deck and persists it across mounts', async () => {
  localStorage.setItem('pcc-appearance', JSON.stringify({ autoUpdateCheck: false }));
  function Settings({ deck }) {
    const appearance = useAppearance(null, null, true);
    return <I18nProvider><AppearanceFrame appearance={appearance}>
      {deck ? <DeckProfiles device={hub} sources={[]} status={{}} ambientMinutes={0} onAmbientMinutes={() => {}} />
        : <AppearanceDialog appearance={appearance} initialCategory="appearance" />}
    </AppearanceFrame></I18nProvider>;
  }
  const controls = () => within(screen.getByRole('group', { name: 'Glass effect' }));
  const appearance = render(<Settings />);
  expect(screen.getByRole('group', { name: 'Glass effect', description:
    'Refractive glass bends what’s behind it in the Deck touch strip. Cards on Today, Control and Scratchpad refract the wallpaper only when you set a wallpaper and select Liquid Glass as the material. In Safari on iPad, iPhone and Mac, refraction works on images only and may use more battery.',
  })).toBeTruthy();
  expect(controls().getByRole('button', { name: 'Classic', exact: true }).getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(controls().getByRole('button', { name: 'Refractive', exact: true }));
  expect(JSON.parse(localStorage.getItem('pcc-appearance')).glassEffect).toBe('refractive');
  appearance.unmount();

  render(<Settings deck />);
  const display = screen.getByRole('region', { name: 'Display on this device' });
  expect(within(display).getByRole('group', { name: 'Glass effect' })).toBeTruthy();
  expect(controls().getByRole('button', { name: 'Refractive', exact: true }).getAttribute('aria-pressed')).toBe('true');
  fireEvent.click(controls().getByRole('button', { name: 'Classic', exact: true }));
  expect(JSON.parse(localStorage.getItem('pcc-appearance')).glassEffect).toBe('classic');
  await act(async () => {});
});

it('keeps the open draft when WebKit rejects the optional import without a filename', async () => {
  vi.resetModules();
  const failed = vi.fn(() => { throw new TypeError('Importing a module script failed.'); });
  vi.doMock('../src/GlisseGlass.jsx', failed);
  try {
    const { GlassEffectProvider, useRefractiveGlass } = await import('../src/glassEffect.jsx');
    function Draft() {
      const Glass = useRefractiveGlass();
      return <><input aria-label="draft" defaultValue="unsaved" />{Glass && <Glass />}</>;
    }
    render(<GlassEffectProvider effect="refractive"><Draft /></GlassEffectProvider>);
    await waitFor(() => expect(failed).toHaveBeenCalledOnce());
    expect(screen.getByLabelText('draft').value).toBe('unsaved');
  } finally { vi.doUnmock('../src/GlisseGlass.jsx'); }
});

it('does not reload the app when the optional Glisse chunk fails to preload', async () => {
  const lazy = await import('../src/lazyWithRetry.js');
  const reload = vi.spyOn(lazy, 'reloadOnce').mockImplementation(() => {});
  vi.doMock('react-dom/client', () => ({ createRoot: () => ({ render: vi.fn() }) }));
  await import('../src/main.jsx').catch(() => {});
  const glisse = new Event('vite:preloadError', { cancelable: true });
  glisse.payload = new Error('Failed to fetch dynamically imported module: /assets/GlisseGlass-abc.js');
  window.dispatchEvent(glisse);
  // Vite rethrows into the import promise, where optional glass falls back.
  expect(glisse.defaultPrevented).toBe(false);
  const anonymous = new Event('vite:preloadError', { cancelable: true });
  anonymous.payload = new TypeError('Importing a module script failed.');
  window.dispatchEvent(anonymous);
  expect(anonymous.defaultPrevented).toBe(false);
  expect(reload).not.toHaveBeenCalled();
  reload.mockRestore();
});
