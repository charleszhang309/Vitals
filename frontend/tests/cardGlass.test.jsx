import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AppearanceFrame } from '../src/appearance.jsx';
import { CardGlassPage } from '../src/cardGlass.jsx';
import ControlPage, { NowPlaying } from '../src/ControlPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import TodayPage from '../src/TodayPage.jsx';

const { loadGlass, pendingFrames } = vi.hoisted(() => ({ loadGlass: vi.fn(), pendingFrames: new Set() }));
vi.mock('../src/GlisseGlass.jsx', async () => {
  const { useEffect } = await import('react');
  loadGlass();
  return { default: function MockGlass(props) {
    useEffect(() => {
      let frame;
      function draw() {
        pendingFrames.delete(frame);
        frame = requestAnimationFrame(draw);
        pendingFrames.add(frame);
      }
      draw();
      return () => {
        cancelAnimationFrame(frame);
        pendingFrames.delete(frame);
      };
    }, []);
    return <div data-testid="card-optics" {...props} />;
  } };
});

const hub = { name: 'Hub', device_id: 'hub' };
const track = { title: 'Song', artist: 'Artist', status: 'paused', session_id: 'music', position_seconds: 12,
  duration_seconds: 100, actions: { previous: true, play: true, next: true } };
const media = { track, sessions: [track] };
const layerSelector = '.card-glass-layer';
const backdropSelector = '.wallpaper img[data-glisse-backdrop]';
let observers;

beforeEach(() => {
  observers = [];
  vi.stubGlobal('IntersectionObserver', class {
    cards = new Set();
    constructor(callback) {
      this.callback = callback;
      observers.push(this);
    }
    observe(card) { this.cards.add(card); }
    unobserve(card) { this.cards.delete(card); }
    disconnect() { this.cards.clear(); }
  });
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.stubGlobal('fetch', vi.fn(async (url) => Response.json(url.pathname === '/api/scratchpad' ? [] : { items: [] })));
});

afterEach(() => vi.useRealTimers());

function frame(children, { effect = 'refractive', wallpaper = 'wallpaper-v1', material = 'glass' } = {}) {
  const appearance = { preferences: { strength: 60, opacity: 46, material, glassEffect: effect }, wallpaper };
  return <I18nProvider><AppearanceFrame appearance={appearance}>{children}</AppearanceFrame></I18nProvider>;
}

function intersect(observer, cards = [...observer.cards], isIntersecting = true) {
  act(() => observer.callback(cards.map((target) => ({ target, isIntersecting }))));
}

function panels(count) {
  return <CardGlassPage>{Array.from({ length: count }, (_, key) =>
    <section className="surface panel" key={key}><button type="button">Card {key}</button></section>)}</CardGlassPage>;
}

it('only loads the card lens for a refractive wallpaper with the glass material', async () => {
  const page = panels(1);
  const { container, rerender } = render(frame(page, { effect: 'classic' }));
  await act(async () => rerender(frame(page, { wallpaper: null })));
  await act(async () => rerender(frame(page, { material: 'acrylic' })));
  expect(loadGlass).not.toHaveBeenCalled();
  expect(observers).toHaveLength(0);
  expect(container.querySelector(backdropSelector)).toBeNull();

  rerender(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  expect(loadGlass).toHaveBeenCalledOnce();
  expect(container.querySelector(backdropSelector)).toBeNull();
  const observer = observers[0];
  const [card] = observer.cards;
  const button = screen.getByRole('button', { name: 'Card 0' });
  const clicked = vi.fn();
  button.addEventListener('click', clicked);
  intersect(observer);
  expect(card.firstElementChild).toMatchObject({ className: 'card-glass-layer' });
  expect(card.firstElementChild.getAttribute('aria-hidden')).toBe('true');
  expect(screen.getByTestId('card-optics').parentElement).toBe(card.firstElementChild);
  expect(container.querySelector(backdropSelector)).toBeTruthy();
  fireEvent.click(button);
  expect(clicked).toHaveBeenCalledOnce();

  rerender(frame(page, { effect: 'classic' }));
  expect(card.querySelector(layerSelector)).toBeNull();
  expect(container.querySelector(backdropSelector)).toBeNull();
  expect(observer.cards.size).toBe(0);
});

it('budgets eight lenses and releases them when cards exit, the tab is hidden or the page changes', async () => {
  const { container, rerender } = render(frame(panels(11)));
  await waitFor(() => expect(observers[0]?.cards.size).toBe(11));
  const observer = observers[0];
  const cards = [...observer.cards];
  intersect(observer, cards.slice(0, 10));
  expect(screen.getAllByTestId('card-optics')).toHaveLength(8);
  expect(cards[8].querySelector(layerSelector)).toBeNull();
  expect(cards[10].querySelector(layerSelector)).toBeNull();

  intersect(observer, [cards[0]], false);
  expect(cards[0].querySelector(layerSelector)).toBeNull();
  expect(cards[8].querySelector(layerSelector)).toBeTruthy();
  expect(screen.getAllByTestId('card-optics')).toHaveLength(8);

  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  expect(container.querySelector(layerSelector)).toBeNull();
  expect(container.querySelector(backdropSelector)).toBeNull();
  expect(pendingFrames.size).toBe(0);
  hidden.mockReturnValue(false);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  const reopened = observers.at(-1);
  expect(reopened).not.toBe(observer);
  intersect(reopened, [cards[1]]);
  expect(screen.getAllByTestId('card-optics')).toHaveLength(1);
  rerender(frame(<p>Another page</p>));
  expect(pendingFrames.size).toBe(0);
  expect(container.querySelector(backdropSelector)).toBeNull();
});

it.each(['prefers-reduced-motion', 'prefers-reduced-transparency'])('releases lenses when %s changes', async (query) => {
  const matchMedia = window.matchMedia;
  const preference = Object.assign(new EventTarget(), { matches: false });
  vi.stubGlobal('matchMedia', (mediaQuery) => mediaQuery.includes(`${query}: reduce`) ? preference : matchMedia(mediaQuery));
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  intersect(observers[0]);
  expect(screen.getByTestId('card-optics')).toBeTruthy();

  preference.matches = true;
  act(() => preference.dispatchEvent(new Event('change')));
  expect(container.querySelector(layerSelector)).toBeNull();
  expect(container.querySelector(backdropSelector)).toBeNull();
  expect(pendingFrames.size).toBe(0);
});

it('keeps static frost with zero Glisse frames after 250 ms and wakes for scroll, resize and card interaction', async () => {
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'requestAnimationFrame', 'cancelAnimationFrame'] });
  intersect(observers[0]);
  const layer = container.querySelector(layerSelector);
  const elapsed = (ms) => act(() => vi.advanceTimersByTime(ms));
  expect(pendingFrames.size).toBe(1);

  for (const event of [
    () => fireEvent.scroll(window),
    () => fireEvent(window, new Event('resize')),
    () => fireEvent.pointerOver(screen.getByRole('button')),
    () => fireEvent.pointerDown(screen.getByRole('button')),
  ]) {
    elapsed(249);
    event();
    elapsed(249);
    expect(pendingFrames.size).toBe(1);
    elapsed(1);
    expect(pendingFrames.size).toBe(0);
    expect(screen.queryByTestId('card-optics')).toBeNull();
    expect(container.querySelector(layerSelector)).toBe(layer);
    expect(container.querySelector(backdropSelector)).toBeNull();
    elapsed(500);
    expect(pendingFrames.size).toBe(0);
    event();
    expect(pendingFrames.size).toBe(1);
  }
});

it.each([
  ['Today', <TodayPage hub={hub} media={{ current: track }} widgets={{ host: false, calendar: false }}
    cardWidths={{}} cardOrder={['weather']} calendar={{}} />, '.overview-widget'],
  ['Control', <ControlPage hub={hub} media={media} devices={[]} power={{ data: null }} />, '.player-card'],
  ['Scratchpad', <ScratchpadPage hub={hub} />, '.composer'],
])('renders the lens inside a %s card and skips chrome and dialogs', async (_, page, selector) => {
  const { container } = render(frame(<>
    <header className="app-header surface" />
    {page}
    <NowPlaying media={media} sound={{ available: true, percent: 35 }} />
  </>));
  await waitFor(() => expect(observers[0]?.cards.has(container.querySelector(selector))).toBe(true));
  const observer = observers[0];
  intersect(observer);
  const card = container.querySelector(selector);
  expect(card.firstElementChild.matches(layerSelector)).toBe(true);
  expect(container.querySelector('.app-header').querySelector(layerSelector)).toBeNull();
  expect(container.querySelector('.page-heading').querySelector(layerSelector)).toBeNull();
  expect(screen.getByRole('dialog').querySelector(layerSelector)).toBeNull();
});

it('keeps the Classic card when the optional Glisse chunk fails to load', async () => {
  vi.resetModules();
  const failed = vi.fn(() => { throw new TypeError('Importing a module script failed.'); });
  vi.doMock('../src/GlisseGlass.jsx', failed);
  try {
    const { AppearanceFrame: FreshFrame } = await import('../src/appearance.jsx');
    const { CardGlassPage: FreshPage } = await import('../src/cardGlass.jsx');
    const appearance = { preferences: { strength: 60, opacity: 46, material: 'glass', glassEffect: 'refractive' },
      wallpaper: 'wallpaper-v1' };
    const { container } = render(<FreshFrame appearance={appearance}><FreshPage>
      <section className="surface"><button type="button">Keep working</button></section>
    </FreshPage></FreshFrame>);
    await waitFor(() => expect(failed).toHaveBeenCalledOnce());
    expect(screen.getByRole('button', { name: 'Keep working' })).toBeTruthy();
    expect(container.querySelector(layerSelector)).toBeNull();
    expect(container.querySelector(backdropSelector)).toBeNull();
  } finally {
    vi.doUnmock('../src/GlisseGlass.jsx');
  }
});
