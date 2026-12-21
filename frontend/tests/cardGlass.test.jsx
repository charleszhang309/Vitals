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

const { loadGlass, pendingFrames, renderLoop } = vi.hoisted(() => ({
  loadGlass: vi.fn(), pendingFrames: new Set(), renderLoop: { running: true, callbacks: 0, draws: 0 },
}));
vi.mock('../src/GlisseGlass.jsx', async () => {
  const { useEffect, useRef } = await import('react');
  loadGlass();
  return { default: function MockGlass(props) {
    const optics = useRef(null);
    useEffect(() => {
      let frame;
      function schedule() {
        frame = requestAnimationFrame(draw);
        pendingFrames.add(frame);
      }
      function draw() {
        pendingFrames.delete(frame);
        renderLoop.callbacks++;
        if (renderLoop.running && !optics.current.dataset.drawn) {
          renderLoop.draws++;
          optics.current.dataset.drawn = 'whole';
        }
        schedule();
      }
      schedule();
      return () => {
        cancelAnimationFrame(frame);
        pendingFrames.delete(frame);
      };
    }, []);
    return <div data-testid="card-optics" ref={optics} {...props}><i className="lg-drawn"><canvas width={64} height={48} /></i></div>;
  } };
});

const hub = { name: 'Hub', device_id: 'hub' };
const track = { title: 'Song', artist: 'Artist', status: 'paused', session_id: 'music', position_seconds: 12,
  duration_seconds: 100, actions: { previous: true, play: true, next: true } };
const media = { track, sessions: [track] };
const layerSelector = '.card-glass-layer';
const backdropSelector = '.wallpaper img[data-glisse-backdrop]';
const frozenSelector = '.card-glass-snapshot:not([hidden])';
const readyLensSelector = '.card-glass-lens.is-ready';
let observers;
let sizes;
let context;

beforeEach(() => {
  observers = [];
  sizes = [];
  Object.assign(renderLoop, { running: true, callbacks: 0, draws: 0 });
  context = { drawImage: vi.fn(), getImageData: vi.fn(() => ({ data: [0, 0, 0, 255] })) };
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context);
  vi.stubGlobal('IntersectionObserver', class {
    cards = new Set();
    takeRecords = vi.fn(() => []);
    constructor(callback, options) {
      this.callback = callback;
      this.options = options;
      observers.push(this);
    }
    observe(card) { this.cards.add(card); }
    unobserve(card) { this.cards.delete(card); }
    disconnect() { this.cards.clear(); }
  });
  vi.stubGlobal('ResizeObserver', class {
    targets = new Set();
    constructor(callback) {
      this.callback = callback;
      sizes.push(this);
    }
    observe(target) { this.targets.add(target); }
    unobserve(target) { this.targets.delete(target); }
    disconnect() { this.targets.clear(); }
  });
  vi.stubGlobal('fetch', vi.fn(async (url) => Response.json(url.pathname === '/api/scratchpad' ? [] : { items: [] })));
});

afterEach(() => vi.useRealTimers());

function frame(children, { effect = 'refractive', wallpaper = 'wallpaper-v1', material = 'glass', opacity = 46 } = {}) {
  const appearance = { preferences: { strength: 60, opacity, material, glassEffect: effect }, wallpaper };
  return <I18nProvider><AppearanceFrame appearance={appearance}>{children}</AppearanceFrame></I18nProvider>;
}

function intersect(observer, cards = [...observer.cards], isIntersecting = true, width = 300, height = 180) {
  act(() => observer.callback(cards.map((target) => ({ target, isIntersecting, intersectionRect: { width, height } }))));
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

const styles = postcss.parse(readFileSync('src/styles.css', 'utf8'));
const surface = '.app-frame.has-wallpaper .surface[data-card-glass]';
const dark = ':root[data-theme="dark"] ';
function declarations(selector, parent = styles) {
  const values = {};
  parent.walkRules((rule) => {
    if (rule.parent === parent && rule.selectors.includes(selector)) rule.walkDecls((declaration) => {
      values[declaration.prop] = declaration.value;
    });
  });
  return values;
}

it('tints inside Glisse and matches the faux backing to the canvas tint', () => {
  const lens = '.card-glass-lens';
  const frost = `${layerSelector}::before`;
  const rim = `${layerSelector}::after`;

  expect(declarations(surface)).toMatchObject({
    '--card-glass-tint': 'max(0.76, var(--overlay-opacity))',
    '--muted': '#454752', '--unit': 'var(--muted)', '--link': '#004392', '--error': '#8c1c16',
    'background-color': 'rgb(var(--backdrop-rgb) / calc((var(--card-glass-tint) - var(--overlay-opacity)) / max(0.0001, 1 - var(--overlay-opacity))))',
    'background-image': 'none',
  });
  expect(declarations('.app-frame.has-wallpaper .surface:has(> .card-glass-layer)')).toMatchObject({
    isolation: 'isolate',
    '-webkit-backdrop-filter': 'none', 'backdrop-filter': 'none',
  });
  expect(declarations(`:root[data-theme="dark"] ${surface}`)).toMatchObject({
    '--card-glass-tint': 'max(0.68, var(--overlay-opacity))',
    '--muted': '#dadade', '--link': '#b6d6ff', '--error': '#ffb4ad',
  });
  expect(declarations(layerSelector)).toMatchObject({
    '--lg-glass': 'rgb(var(--backdrop-rgb) / var(--card-glass-tint))',
    '--lg-blur': '1px', '--lg-saturate': '1', '--lg-glass-bend': '2.35',
    '--lg-glass-depth': '0.28', '--lg-glass-dispersion': '0', '--lg-rim-shine': '0',
    '--lg-edge': 'transparent', '--lg-drop': 'transparent',
  });
  expect(declarations(`${lens}::after`)).toEqual({});
  expect(declarations(lens).opacity).toBe('0');
  expect(declarations(readyLensSelector)).toMatchObject({
    opacity: '1', transition: 'opacity var(--card-glass-fade-in) ease-out',
  });
  expect(declarations(`.card-glass-page.is-scrolling ${lens}`).opacity).toBe('0');
  expect(declarations(frost)).toMatchObject({
    '-webkit-backdrop-filter': 'blur(var(--lg-blur))',
    'backdrop-filter': 'blur(var(--lg-blur))',
  });
  expect(declarations(rim)).toMatchObject({
    '-webkit-backdrop-filter': 'blur(6px)', 'backdrop-filter': 'blur(6px)',
    '-webkit-mask-image': 'var(--card-glass-rim-mask)', 'mask-image': 'var(--card-glass-rim-mask)',
  });
  const safari = styles.nodes.find((node) => node.name === 'supports' && node.params === '(font: -apple-system-body)');
  const cardLayer = `.surface[data-card-glass] > ${layerSelector}`;
  expect(declarations(layerSelector)['z-index']).toBe('-1');
  expect(declarations(cardLayer, safari)['z-index']).toBe('0');
  expect(declarations(`${cardLayer} ~ *`, safari).isolation).toBe('isolate');
  expect(declarations(frost, safari)['-webkit-backdrop-filter']).toBe('blur(1px)');
  expect(declarations(rim, safari)['-webkit-backdrop-filter']).toBe('blur(6px)');
  for (const pseudo of ['::before', '::after']) {
    expect(declarations(`${layerSelector}:not([data-clipped]):has(> ${readyLensSelector})${pseudo}`)).toMatchObject({
      visibility: 'hidden', transition: 'visibility 0s var(--card-glass-fade-in)',
    });
  }
});

function rgb(color) {
  if (color.startsWith('#')) return color.slice(1).match(/../g).map(channel => parseInt(channel, 16));
  return color.match(/[\d.]+/g).map(Number);
}

function over([r, g, b, alpha = 1], background) {
  return [r, g, b].map((channel, i) => channel * alpha + background[i] * (1 - alpha));
}

function contrast(foreground, background) {
  const luminance = channels => channels.reduce((sum, channel, i) => {
    const v = channel / 255;
    return sum + [0.2126, 0.7152, 0.0722][i] * (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
  }, 0.05);
  const a = luminance(rgb(foreground));
  const b = luminance(background);
  return Math.max(a, b) / Math.min(a, b);
}

it.each(['light', 'dark'])('keeps %s wallpaper actions and card labels readable over black and white', theme => {
  const themed = selector => ({ ...declarations(selector), ...(theme === 'dark' && declarations(dark + selector)) });
  const root = { ...declarations(':root'), ...(theme === 'dark' && declarations(dark.trim())) };
  const card = themed(surface);
  const actions = themed('.app-frame.has-wallpaper .page-actions');
  const pill = declarations('.has-wallpaper .page-actions');
  expect(pill).toMatchObject({ width: 'fit-content', 'margin-inline-start': 'auto', 'border-radius': 'var(--radius-pill)' });
  expect(declarations('.page-actions').background).toBeUndefined();
  expect(declarations('[data-card-glass] .calendar-preview-date > span').color).toBe('var(--error)');
  expect(declarations('.power-card .segment[aria-pressed="true"]').color).toBe('var(--link)');
  const warning = theme === 'dark' ? root['--amber-text'] :
    declarations(':root:not([data-theme="dark"]) [data-card-glass] .host-warning').color;
  const tint = rgb(card['--card-glass-tint'])[0];
  const powerTrack = themed('.power-card[data-card-glass] .segments').background ?? root['--track'];
  const highlight = (selector, base) => {
    const fill = themed(selector + ' .segment-highlight')['--selected'] ?? root['--selected'];
    // The top of the sheen is the brightest point on a dark selected segment.
    const selected = over(rgb(fill), base);
    return theme === 'dark' ? over(rgb(root['--glass-pill-sheen'].match(/rgb\([^)]+\)/)[0]), selected) : selected;
  };
  for (const wallpaper of [[0, 0, 0], [255, 255, 255]]) {
    const backing = over([...rgb(root['--backdrop-rgb']), tint], wallpaper);
    for (const color of [card['--muted'], card['--link'], card['--error'], warning]) {
      expect(contrast(color, backing)).toBeGreaterThanOrEqual(4.5);
    }
    const track = over(rgb(powerTrack), backing);
    expect(contrast(card['--link'], highlight('.power-card[data-card-glass]', track))).toBeGreaterThanOrEqual(4.5);
    const controls = over([...rgb(root['--surface-rgb']), rgb(pill.background)[0]], wallpaper);
    const devices = over(rgb(root['--track']), controls);
    expect(contrast(actions['--link'], controls)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(actions['--link'], devices)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(actions['--muted'], devices)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(root['--text'], highlight('.has-wallpaper .page-actions', devices))).toBeGreaterThanOrEqual(4.5);
  }
});

it('insets the overview keyboard outline inside the clipped card', () => {
  expect(declarations('.overview-widget > .detail-link:focus-visible')['outline-offset']).toBe('-4px');
});

it('uses a tint in place of per-card backdrop passes on the Safari wallpaper grid in both themes', () => {
  const multiColumn = styles.nodes.find((node) => node.name === 'media' && node.params === '(width > 620px)');
  const safari = multiColumn?.nodes.find((node) => node.name === 'supports' && node.params === '(font: -apple-system-body)');
  expect(safari).toBeDefined();

  const card = '.has-wallpaper .overview-grid > .surface';
  expect(declarations(card, safari)).toMatchObject({
    '-webkit-backdrop-filter': 'none', 'backdrop-filter': 'none',
  });
  expect(declarations(`${card}:not([data-card-glass])`, safari)['background-color']).toBe('rgb(var(--surface-rgb) / 0.88)');
  for (const pseudo of ['::before', '::after']) {
    expect(declarations(`${card} > ${layerSelector}${pseudo}`, safari).content).toBe('none');
  }
  const light = declarations(':root');
  const refractive = declarations(surface);
  for (const wallpaper of [[0, 0, 0], [255, 255, 255]]) {
    const classicBacking = over([...rgb(light['--surface-rgb']), 0.88], wallpaper);
    const refractiveBacking = over([...rgb(light['--backdrop-rgb']), rgb(refractive['--card-glass-tint'])[0]], wallpaper);
    expect(contrast(light['--text'], classicBacking)).toBeGreaterThanOrEqual(4.5);
    expect(contrast(light['--text'], refractiveBacking)).toBeGreaterThanOrEqual(4.5);
  }
});

it('prioritises visible area over insertion order without dropping the ninth card palette', async () => {
  const { rerender } = render(frame(panels(9)));
  await waitFor(() => expect(observers[0]?.cards.size).toBe(9));
  const observer = observers[0];
  const cards = [...observer.cards];
  expect(observer.options.threshold).toContain(0.5);
  intersect(observer, cards.slice(0, 8));
  intersect(observer, [cards[0]], true, 400, 10);
  intersect(observer, [cards[8]], true, 200, 180);
  expect(cards[0].querySelector(layerSelector)).toBeNull();
  expect(cards[8].querySelector(layerSelector)).toBeTruthy();
  expect(cards.every(card => card.matches(surface))).toBe(true);
  intersect(observer, [cards[0]], true, 400, 180);
  expect(cards[8].querySelector(layerSelector)).toBeNull();
  expect(cards[8].matches(surface)).toBe(true);
  rerender(frame(panels(9), { effect: 'classic' }));
  expect(cards.some(card => card.hasAttribute('data-card-glass'))).toBe(false);
});

it('reassigns a lens when a fully visible, unmounted card grows in a separate container', async () => {
  const { container } = render(frame(<CardGlassPage>
    {Array.from({ length: 9 }, (_, i) => <div key={i}><section className="surface" /></div>)}
  </CardGlassPage>));
  await waitFor(() => expect(observers[0]?.cards.size).toBe(9));
  const observer = observers[0];
  const cards = [...observer.cards];
  const widths = [120, 120, 120, 120, 120, 120, 120, 100, 60];
  cards.forEach((card, i) => vi.spyOn(card, 'getBoundingClientRect')
    .mockImplementation(() => new DOMRect(0, i * 50, widths[i], 50)));
  intersect(observer, cards.slice(0, 7), true, 120, 50);
  intersect(observer, [cards[7]], true, 100, 50);
  intersect(observer, [cards[8]], true, 60, 50);
  expect(cards[8].querySelector(layerSelector)).toBeNull();

  const resize = sizes.find(({ targets }) => targets.has(cards[8]));
  widths[8] = 120;
  act(() => resize.callback([{ target: cards[8] }]));
  expect(cards[8].querySelector(layerSelector)).toBeTruthy();
  expect(cards[7].querySelector(layerSelector)).toBeNull();
  expect(container.querySelectorAll(layerSelector)).toHaveLength(8);

  await act(async () => {
    widths[8] = 60;
    cards[8].parentElement.classList.add('narrow');
  });
  expect(cards[7].querySelector(layerSelector)).toBeTruthy();
  expect(cards[8].querySelector(layerSelector)).toBeNull();
});

it('ranks clipped areas on scroll settle even when both cards stay between 50% and 75%', async () => {
  const { container } = render(frame(panels(9)));
  await waitFor(() => expect(observers[0]?.cards.size).toBe(9));
  fakeFrameClock();
  const observer = observers[0];
  const cards = [...observer.cards];
  let scroll = 0;
  const tops = [-38, 65, 145, 225, 305, 385, 465, 545, window.innerHeight - 56];
  cards.forEach((card, i) => vi.spyOn(card, 'getBoundingClientRect')
    .mockImplementation(() => new DOMRect(0, tops[i] - scroll, 100, i === 0 || i === 8 ? 100 : 80)));
  intersect(observer, cards.slice(1, 8), true, 100, 80);
  intersect(observer, [cards[0]], true, 100, 62);
  intersect(observer, [cards[8]], true, 100, 56);
  await drawAndFreeze();
  scroll = 8;
  fireEvent.scroll(window);
  await advance(199);
  expect(cards[8].querySelector(layerSelector)).toBeNull();
  await advance(1);
  expect(cards[0].querySelector(layerSelector)).toBeNull();
  expect(cards[8].querySelector(layerSelector)).toBeTruthy();
  await drawAndFreeze();
  expect(container.querySelectorAll(frozenSelector)).toHaveLength(8);
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
});

it.each([{ effect: 'classic' }, { wallpaper: null }])('ignores queued intersections after teardown %o', async options => {
  const page = panels(1);
  const { container, rerender } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  const observer = observers[0];
  const cards = [...observer.cards];
  intersect(observer);
  rerender(frame(page, options));
  expect(observer.takeRecords).toHaveBeenCalledOnce();
  intersect(observer, cards);
  expect(container.querySelector(layerSelector)).toBeNull();
  expect(sizes.every(({ targets }) => !targets.size)).toBe(true);
  expect(pendingFrames.size).toBe(0);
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

function fakeFrameClock() {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'requestAnimationFrame', 'cancelAnimationFrame', 'performance'] });
}

async function advance(ms) {
  await act(async () => { vi.advanceTimersByTime(ms); });
}

async function drawAndFreeze() {
  await advance(32);
  await advance(350);
}

it('copies the current optics and stops Glisse frames while still, then refreshes after visibility changes', async () => {
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  const optics = screen.getByTestId('card-optics');
  expect(container.querySelector(frozenSelector)).toBeNull();
  await advance(32);
  expect(optics.dataset.drawn).toBe('whole');
  expect(pendingFrames.size).toBe(1);
  await advance(350);

  const snapshot = container.querySelector(frozenSelector);
  expect(snapshot).toMatchObject({ width: 64, height: 48 });
  expect(context.drawImage).toHaveBeenCalledExactlyOnceWith(optics.querySelector('canvas'), 0, 0);
  expect(screen.queryByTestId('card-optics')).toBeNull();
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
  const { callbacks, draws } = renderLoop;
  await advance(5000);
  expect(renderLoop).toMatchObject({ callbacks, draws });

  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  expect(snapshot.isConnected).toBe(false);
  await advance(5000);
  expect(renderLoop).toMatchObject({ callbacks, draws });
  hidden.mockReturnValue(false);
  act(() => document.dispatchEvent(new Event('visibilitychange')));
  intersect(observers.at(-1));
  await drawAndFreeze();
  expect(container.querySelector(frozenSelector)).toBeTruthy();
  expect(renderLoop.draws).toBe(draws + 1);
  expect(pendingFrames.size).toBe(0);
});

it('keeps the lens opaque through non-scroll thaws and refreezes after each fresh draw', async () => {
  const page = <CardGlassPage><div className="above" />
    <section className="surface detail-tile">Card</section></CardGlassPage>;
  const measure = HTMLElement.prototype.getBoundingClientRect;
  let cardBox = new DOMRect(0, 30, 300, 300);
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function () {
    if (this.matches(layerSelector)) return cardBox;
    if (this.matches('.wallpaper img')) return new DOMRect(0, 0, 400, 800);
    return measure.call(this);
  });
  const { container, rerender } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();

  function resize(target) {
    const observer = sizes.find(({ targets }) => targets.has(target));
    act(() => observer.callback([{ target }]));
  }
  const card = container.querySelector('.surface');
  const above = container.querySelector('.above');
  for (const invalidate of [
    () => fireEvent(window, new Event('resize')),
    () => { cardBox = new DOMRect(0, 30, 300, 320); resize(card); },
    () => { cardBox = new DOMRect(0, 50, 300, 320); resize(above); },
    () => rerender(frame(page, { opacity: 62 })),
  ]) {
    const snapshot = container.querySelector(frozenSelector);
    const readyLens = container.querySelector(readyLensSelector);
    expect(snapshot.parentElement).toBe(readyLens);
    await act(async () => { invalidate(); });
    const optics = screen.getByTestId('card-optics');
    expect(optics.dataset.drawn).toBeUndefined();
    expect(container.querySelector(frozenSelector)).toBe(snapshot);
    expect(container.querySelector(readyLensSelector)).toBe(readyLens);

    await advance(32);
    expect(optics.dataset.drawn).toBe('whole');
    expect(snapshot.hidden).toBe(true);
    expect(container.querySelector(readyLensSelector)).toBe(readyLens);

    await advance(350);
    expect(container.querySelector(frozenSelector)).toBe(snapshot);
    expect(container.querySelector(readyLensSelector)).toBe(readyLens);
    expect(screen.queryByTestId('card-optics')).toBeNull();
    expect(pendingFrames.size).toBe(0);
  }

  await act(async () => {
    cardBox = new DOMRect(0, 47, 300, 320);
    card.style.translate = '0px -3px';
  });
  expect(container.querySelector(frozenSelector)).toBeTruthy();
  expect(pendingFrames.size).toBe(0);
  expect(context.drawImage).toHaveBeenCalledTimes(5);
});

it.each(['SecurityError', 'null context', 0, 254])('stops after one failed snapshot retry (%s)', async failure => {
  const getContext = HTMLCanvasElement.prototype.getContext;
  if (failure === 'null context') getContext.mockReturnValue(null);
  else if (failure === 'SecurityError') {
    context.getImageData.mockImplementation(() => { throw new DOMException('Tainted canvas', 'SecurityError'); });
  } else context.getImageData.mockReturnValue({ data: [0, 0, 0, failure] });
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  const optics = screen.getByTestId('card-optics');
  await drawAndFreeze();
  expect(container.querySelector(frozenSelector)).toBeNull();
  expect(screen.getByTestId('card-optics')).toBe(optics);
  expect(optics.dataset.drawn).toBe('whole');
  expect(pendingFrames.size).toBe(1);
  await advance(350);
  expect(getContext).toHaveBeenCalledTimes(2);
  expect(container.querySelector(readyLensSelector)).toBeNull();
  expect(container.querySelector(frozenSelector)).toBeNull();
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
  getContext.mockReturnValue(context);
  context.getImageData.mockReturnValue({ data: [0, 0, 0, 255] });
  fireEvent(window, new Event('resize'));
  await drawAndFreeze();
  expect(container.querySelector(frozenSelector)).toBeTruthy();
  expect(pendingFrames.size).toBe(0);
});

it('recovers a transient non-opaque frame on the same revision', async () => {
  context.getImageData.mockReturnValueOnce({ data: [0, 0, 0, 0] });
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();
  await advance(350);
  expect(container.querySelector(frozenSelector)).toBeTruthy();
  expect(renderLoop.draws).toBe(1);
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
});

it.each(['missing', 'empty', 'lost', 'error'])('stops unfinished optics (%s) and recovers on load', async failure => {
  const { container } = render(frame(panels(1)));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  renderLoop.running = failure === 'lost';
  intersect(observers[0]);
  const wallpaper = container.querySelector(backdropSelector);
  const optics = screen.getByTestId('card-optics');
  await advance(32);
  renderLoop.running = false;
  if (failure === 'lost') {
    expect(optics.dataset.drawn).toBe('whole');
    await act(async () => { delete optics.dataset.drawn; });
  }
  if (failure === 'empty') await act(async () => { optics.dataset.drawn = ''; });
  if (failure === 'error') fireEvent.error(wallpaper);
  else await advance(2000);
  expect(context.drawImage).not.toHaveBeenCalled();
  expect(container.querySelector(readyLensSelector)).toBeNull();
  expect(container.querySelector(frozenSelector)).toBeNull();
  expect(container.querySelector(layerSelector)).toBeTruthy();
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
  renderLoop.running = true;
  fireEvent.load(wallpaper);
  await drawAndFreeze();
  expect(container.querySelector(frozenSelector)).toBeTruthy();
  expect(pendingFrames.size).toBe(0);
});

it('keeps the old wallpaper snapshot until the replacement draws and releases it on removal', async () => {
  const page = panels(1);
  const { container, rerender } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();
  const snapshot = container.querySelector(frozenSelector);
  rerender(frame(page, { wallpaper: 'wallpaper-v2' }));
  const wallpaper = container.querySelector(backdropSelector);
  expect(wallpaper.src).toContain('wallpaper-v2');
  await advance(3000);
  expect(container.querySelector(frozenSelector)).toBe(snapshot);
  expect(pendingFrames.size).toBe(0);
  fireEvent.load(wallpaper);
  expect(container.querySelector(frozenSelector)).toBe(snapshot);
  await advance(32);
  expect(snapshot.hidden).toBe(true);
  await advance(350);
  expect(context.drawImage).toHaveBeenCalledTimes(2);
  expect(container.querySelector(frozenSelector)).toBe(snapshot);
  rerender(frame(page, { wallpaper: null }));
  expect(snapshot.isConnected).toBe(false);
  expect(observers[0].cards.size).toBe(0);
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
});

it('re-arms the resolution listener and freezes exactly once per card on each DPR change', async () => {
  const media = window.matchMedia;
  const queries = [];
  vi.stubGlobal('matchMedia', query => {
    if (!query.startsWith('(resolution:')) return media(query);
    const listener = Object.assign(new EventTarget(), { media: query });
    queries.push(listener);
    return listener;
  });
  render(frame(panels(2)));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();
  for (const dpr of [2, 3]) {
    vi.stubGlobal('devicePixelRatio', dpr);
    const previous = queries.at(-1);
    act(() => previous.dispatchEvent(new Event('change')));
    expect(queries.at(-1).media).toBe(`(resolution: ${dpr}dppx)`);
    await drawAndFreeze();
    act(() => previous.dispatchEvent(new Event('change')));
    expect(context.drawImage).toHaveBeenCalledTimes(2 * dpr);
    expect(pendingFrames.size).toBe(0);
  }
});

it('leaves frozen cards alone during nested scrolling and unchanged theme writes', async () => {
  const { container } = render(frame(<CardGlassPage><section className="surface"><textarea /></section>
    <dialog open><div className="modal-body" /></dialog></CardGlassPage>));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();
  const snapshot = container.querySelector(frozenSelector);
  for (const target of container.querySelectorAll('textarea, .modal-body')) {
    fireEvent.wheel(target);
    fireEvent.touchMove(target);
    fireEvent.scroll(target);
    expect(container.querySelector(frozenSelector)).toBe(snapshot);
  }
  await act(async () => {
    const root = document.documentElement;
    if (root.hasAttribute('data-theme')) root.dataset.theme = root.dataset.theme;
    else { root.dataset.theme = 'light'; delete root.dataset.theme; }
  });
  expect(pendingFrames.size).toBe(0);
  expect(vi.getTimerCount()).toBe(0);
});

it('coalesces appearance and viewport changes while scrolling without scrollend', async () => {
  const viewport = new EventTarget();
  vi.stubGlobal('visualViewport', viewport);
  const page = panels(1);
  const { rerender, unmount } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  await drawAndFreeze();
  const root = document.documentElement;
  const theme = root.dataset.theme;
  try {
    fireEvent.scroll(window);
    await advance(120);
    await act(async () => {
      root.dataset.theme = theme === 'dark' ? 'light' : 'dark';
      rerender(frame(page, { opacity: 70 }));
      viewport.dispatchEvent(new Event('resize'));
    });
    await advance(79);
    expect(pendingFrames.size).toBe(0);
    await advance(1);
    expect(pendingFrames.size).toBe(1);
    await drawAndFreeze();
    expect(context.drawImage).toHaveBeenCalledTimes(2);
    expect(renderLoop.draws).toBe(2);
    expect(pendingFrames.size).toBe(0);
  } finally {
    unmount();
    if (theme == null) delete root.dataset.theme;
    else root.dataset.theme = theme;
  }
});

it('shows faux glass during scrolling and waits for a fresh draw before fading back', async () => {
  const viewport = new EventTarget();
  vi.stubGlobal('visualViewport', viewport);
  const page = panels(2);
  const { container, rerender } = render(frame(page));
  await waitFor(() => expect(observers).toHaveLength(1));
  fakeFrameClock();
  intersect(observers[0]);
  const oldOptics = screen.getAllByTestId('card-optics');
  const wrappers = oldOptics.map((lens) => lens.parentElement);
  await drawAndFreeze();
  const backdrop = container.querySelector(backdropSelector);
  const faded = '.card-glass-page.is-scrolling .card-glass-lens';
  expect(container.querySelectorAll(frozenSelector)).toHaveLength(2);
  for (const event of [
    () => fireEvent.scroll(window),
    () => act(() => viewport.dispatchEvent(new Event('scroll'))),
    () => fireEvent.scroll(document),
  ]) {
    event();
    expect(container.querySelectorAll(faded)).toHaveLength(2);
    expect(container.querySelector(frozenSelector)).toBeNull();
    expect(container.querySelector(readyLensSelector)).toBeNull();
    expect(pendingFrames.size).toBe(0);
    fireEvent(window, new Event('scrollend'));
    await advance(199);
    expect(container.querySelectorAll(faded)).toHaveLength(2);
    expect(pendingFrames.size).toBe(0);
  }
  renderLoop.running = false;
  await advance(1);
  const newOptics = screen.getAllByTestId('card-optics');
  expect(newOptics.map((lens) => lens.parentElement)).toEqual(wrappers);
  expect(newOptics[0]).not.toBe(oldOptics[0]);
  expect(container.querySelector(faded)).toBeNull();
  expect(container.querySelector(readyLensSelector)).toBeNull();
  expect(container.querySelector(frozenSelector)).toBeNull();
  await advance(500);
  expect(container.querySelector(readyLensSelector)).toBeNull();
  expect(context.drawImage).toHaveBeenCalledTimes(2);

  renderLoop.running = true;
  await advance(32);
  expect(container.querySelectorAll(readyLensSelector)).toHaveLength(2);
  await advance(260);
  expect(container.querySelector(frozenSelector)).toBeNull();
  await advance(90);
  expect(container.querySelectorAll(frozenSelector)).toHaveLength(2);
  expect(context.drawImage).toHaveBeenCalledTimes(4);
  expect(container.querySelector(backdropSelector)).toBe(backdrop);
  fireEvent.pointerDown(screen.getByRole('button', { name: 'Card 0' }));
  fireEvent.pointerUp(screen.getByRole('button', { name: 'Card 0' }));
  expect(container.querySelectorAll(frozenSelector)).toHaveLength(2);

  fireEvent.scroll(window);
  expect(container.querySelectorAll(faded)).toHaveLength(2);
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

it('fits a partially covered card to the wallpaper before refreshing its optics', async () => {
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
  const wrapper = lens.parentElement;
  const inset = () => layer.style.getPropertyValue('--card-glass-optics-inset');

  expect(inset()).toBe('0px 0px 80px 0px');
  expect(layer.hasAttribute('data-clipped')).toBe(true);
  wallpaperBox = new DOMRect(0, 0, 390, 800);
  act(() => viewport.dispatchEvent(new Event('resize')));
  expect(inset()).toBe('0px 0px 30px 0px');
  expect(screen.getByTestId('card-optics')).not.toBe(lens);
  cardBox = new DOMRect(10, -40, 360, 320);
  fireEvent.scroll(window);
  expect(inset()).toBe('40px 0px 0px 0px');
  expect(screen.getByTestId('card-optics').parentElement).toBe(wrapper);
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
  ['Today', <TodayPage hub={hub} media={{ current: track }} widgets={{ host: false, calendar: false, media: false }}
    cardWidths={{}} cardOrder={['weather']} calendar={{}} />, '.overview-widget'],
  ['Control', <ControlPage hub={hub} media={media}
    devices={[{ name: 'Studio', device_id: 'studio', online: true }]} power={{ data: null }} />, '.player-card'],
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
  const pageHeading = screen.getByRole('heading', { level: 1 });
  expect(pageHeading.classList.contains('sr-only')).toBe(true);
  expect(container.querySelector(`.page-actions ${layerSelector}`)).toBeNull();
  if (selector === '.overview-widget') expect(pageHeading.nextElementSibling).toBe(card.parentElement);
  if (selector === '.player-card') expect(pageHeading.nextElementSibling.querySelector('.device-picker')).toBeTruthy();
  if (selector === '.composer') expect(pageHeading.nextElementSibling.querySelector('button[aria-haspopup="dialog"]')).toBeTruthy();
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
