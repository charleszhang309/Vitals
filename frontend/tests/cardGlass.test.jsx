import { readFileSync } from 'node:fs';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import postcss from 'postcss';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { AppearanceFrame } from '../src/appearance.jsx';
import { CardGlassPage } from '../src/cardGlass.jsx';
import ControlPage, { NowPlaying } from '../src/ControlPage.jsx';
import { TouchStrip } from '../src/DeckTouchStrip.jsx';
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
  expect(container.querySelector(backdropSelector)).toBeTruthy();
  expect(container.querySelector(layerSelector)).toBeNull();
  const observer = observers[0];
  const [card] = observer.cards;
  const button = screen.getByRole('button', { name: 'Card 0' });
  const clicked = vi.fn();
  button.addEventListener('click', clicked);
  intersect(observer);
  expect(card.firstElementChild).toMatchObject({ className: 'card-glass-layer' });
  expect(card.firstElementChild.getAttribute('aria-hidden')).toBe('true');
  const lens = screen.getByTestId('card-optics').parentElement;
  expect(lens).toMatchObject({ className: 'card-glass-lens', parentElement: card.firstElementChild });
  expect(button.parentElement).toBe(card);
  expect(container.querySelector(backdropSelector)).toBeTruthy();
  fireEvent.click(button);
  expect(clicked).toHaveBeenCalledOnce();

  rerender(frame(page, { effect: 'classic' }));
  expect(card.querySelector(layerSelector)).toBeNull();
  expect(container.querySelector(backdropSelector)).toBeNull();
  expect(observer.cards.size).toBe(0);
});

it('paints the card tint above the optics and behind the content', () => {
  const styles = postcss.parse(readFileSync('src/styles.css', 'utf8'));
  const declarations = (selector) => {
    const values = {};
    styles.walkRules((rule) => {
      if (rule.selectors.includes(selector)) rule.walkDecls((declaration) => {
        values[declaration.prop] = declaration.value;
      });
    });
    return values;
  };
  const lens = '.card-glass-lens';
  const optics = `${lens} > .card-glass-optics`;
  const scrim = declarations(`${lens}::after`);

  expect(declarations('.app-frame.has-wallpaper .surface:has(> .card-glass-layer)')).toMatchObject({
    isolation: 'isolate',
    'background-color': 'transparent',
  });
  expect(declarations(layerSelector)).toMatchObject({ 'z-index': '-1', '--lg-glass': 'transparent' });
  expect(scrim).toMatchObject({
    content: '""', position: 'absolute', inset: '0', 'border-radius': 'inherit', 'pointer-events': 'none',
    'background-color': 'rgb(var(--backdrop-rgb) / var(--card-glass-tint))',
  });
  expect(Number(scrim['z-index'])).toBeGreaterThan(Number(declarations(optics)['z-index']));
  expect(declarations(lens).opacity).toBe('0');
  expect(declarations(`${lens}:has(> .card-glass-optics[data-drawn="whole"])`).opacity).toBe('1');
  expect(declarations(`.card-glass-page.is-scrolling ${lens}`).opacity).toBe('0');
});

it('budgets eight lenses and releases them when cards exit, the tab is hidden or the page changes', async () => {
  const { container, rerender } = render(frame(panels(11)));
  await waitFor(() => expect(observers[0]?.cards.size).toBe(11));
  const observer = observers[0];
  const cards = [...observer.cards];
  intersect(observer, [cards[10]]);
  const entering = cards[10].querySelector(layerSelector);
  expect(entering).toBeTruthy();
  intersect(observer, [cards[10]], false);
  expect(entering.isConnected).toBe(false);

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

it('crossfades the same lens wrappers after scroll activity and leaves them alone for resize and taps', async () => {
  const viewport = new EventTarget();
  vi.stubGlobal('visualViewport', viewport);
  const page = panels(2);
  const { container, rerender } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'requestAnimationFrame', 'cancelAnimationFrame'] });
  intersect(observers[0]);
  const optics = screen.getAllByTestId('card-optics');
  const wrappers = optics.map((lens) => lens.parentElement);
  const backdrop = container.querySelector(backdropSelector);
  const faded = '.card-glass-page.is-scrolling .card-glass-lens';
  const expectLenses = (scrolling) => {
    const current = screen.getAllByTestId('card-optics');
    expect(current).toHaveLength(optics.length);
    optics.forEach((lens, index) => {
      expect(current[index]).toBe(lens);
      expect(lens.parentElement).toBe(wrappers[index]);
      expect(wrappers[index].matches(faded)).toBe(scrolling);
    });
    expect(container.querySelector(backdropSelector)).toBe(backdrop);
    expect(pendingFrames.size).toBe(2);
  };

  expectLenses(false);
  for (const event of [
    () => fireEvent.scroll(window),
    () => act(() => viewport.dispatchEvent(new Event('scroll'))),
    () => fireEvent.touchMove(screen.getByRole('button', { name: 'Card 0' })),
    () => fireEvent.wheel(screen.getByRole('button', { name: 'Card 1' })),
  ]) {
    event();
    expectLenses(true);
    act(() => vi.advanceTimersByTime(199));
    expectLenses(true);
  }
  act(() => vi.advanceTimersByTime(1));
  expectLenses(false);

  for (const event of [
    () => fireEvent(window, new Event('resize')),
    () => fireEvent.pointerDown(container),
    () => fireEvent.pointerDown(screen.getByRole('button', { name: 'Card 0' })),
    () => fireEvent.pointerUp(screen.getByRole('button', { name: 'Card 1' })),
  ]) {
    event();
    expectLenses(false);
  }

  fireEvent.scroll(window);
  expectLenses(true);
  rerender(frame(page, { effect: 'classic' }));
  expect(container.querySelector('.card-glass-page.is-scrolling')).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
});

it('disables root rubber-band overscroll only while a wallpaper is shown', () => {
  const selectors = [];
  postcss.parse(readFileSync('src/styles.css', 'utf8')).walkDecls('overscroll-behavior-y', (declaration) => {
    if (declaration.value === 'none') selectors.push(...declaration.parent.selectors);
  });
  const blocksOverscroll = (element) => selectors.some((selector) => element.matches(selector));
  const view = (wallpaper) => frame(panels(1), { effect: 'classic', wallpaper });
  const { rerender } = render(view(null));

  for (const wallpaper of [null, 'wallpaper-v1', null]) {
    rerender(view(wallpaper));
    expect(blocksOverscroll(document.documentElement)).toBe(Boolean(wallpaper));
    expect(blocksOverscroll(document.body)).toBe(Boolean(wallpaper));
  }
});

it('fits a partially covered card to the wallpaper during viewport changes without replacing its lens', async () => {
  const viewport = new EventTarget();
  vi.stubGlobal('visualViewport', viewport);
  const measure = HTMLElement.prototype.getBoundingClientRect;
  let cardBox = new DOMRect(10, 510, 360, 320);
  let wallpaperBox = new DOMRect(0, 0, 390, 750);
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
    if (this.matches(layerSelector)) return cardBox;
    if (this.matches('.wallpaper img')) return wallpaperBox;
    return measure.call(this);
  });

  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  intersect(observers[0]);
  const layer = container.querySelector(layerSelector);
  const lens = screen.getByTestId('card-optics');
  const inset = () => layer.style.getPropertyValue('--card-glass-optics-inset');

  expect(inset()).toBe('0px 0px 80px 0px');
  wallpaperBox = new DOMRect(0, 0, 390, 800);
  act(() => viewport.dispatchEvent(new Event('resize')));
  expect(inset()).toBe('0px 0px 30px 0px');
  cardBox = new DOMRect(10, -40, 360, 320);
  fireEvent.scroll(window);
  expect(inset()).toBe('40px 0px 0px 0px');
  expect(screen.getByTestId('card-optics')).toBe(lens);
});

it('keeps Deck lenses independent of card visibility and wallpaper', async () => {
  const strip = (visible) => <TouchStrip visible={visible} deviceId="hub" track={track}
    faders={{ values: { available: true, percent: 35, input_percent: 50 } }} />;
  const view = (visible) => frame(<>{panels(1)}{strip(visible)}</>, { wallpaper: null });
  const { container, rerender } = render(view(true));
  const deckOptics = () => [...container.querySelectorAll('.deck-glass-layer')];
  await waitFor(() => expect(deckOptics()).toHaveLength(3));
  const lenses = deckOptics();
  fireEvent.pointerDown(screen.getByRole('button', { name: 'Card 0' }));
  expect(deckOptics()).toEqual(lenses);
  expect(container.querySelector(layerSelector)).toBeNull();
  expect(container.querySelector(backdropSelector)).toBeNull();

  rerender(view(false));
  expect(deckOptics()).toHaveLength(0);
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
