import { memo, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useCardRefractiveGlass } from './glassEffect.jsx';

const lensBudget = 8;
const scrollIdleDelay = 200;
const scrollFadeOut = 100;
const snapshotDelay = 350;
const drawDeadline = 2000;
const backdropAttribute = 'data-glisse-backdrop';
const cardSelector = '.surface:not(.scratch-clipboard-toast)';
const overlaySelector = 'dialog, [role="dialog"], [popover]';
const layerSelector = '.card-glass-layer';
const opticsInset = '--card-glass-optics-inset';

function copyFrame(optics, snapshot) {
  const source = optics.querySelector('.lg-drawn > canvas');
  if (optics.dataset.drawn !== 'whole' || !source?.width || !source.height) return false;
  try {
    snapshot.width = source.width;
    snapshot.height = source.height;
    const context = snapshot.getContext('2d');
    context.drawImage(source, 0, 0);
    // Whole-image refraction is opaque at the centre. This also detects a tainted copy.
    if (context.getImageData(source.width >> 1, source.height >> 1, 1, 1).data[3] === 255) return true;
  } catch {
    // Tainted canvases and unavailable contexts fall back to CSS glass.
  }
  snapshot.width = 0;
  snapshot.height = 0;
  return false;
}

const CardGlass = memo(function CardGlass({ Glass, revision, live, scrolling }) {
  const lens = useRef(null);
  const snapshot = useRef(null);
  const [captured, setCaptured] = useState(null);
  const [drawn, setDrawn] = useState(null);
  const settled = captured?.revision === revision;
  const rendering = live && !settled;
  const showSnapshot = live && !scrolling && captured && !captured.stale && !captured.failed && (settled || drawn !== revision);
  const ready = !scrolling && (showSnapshot || (rendering && drawn === revision));

  useLayoutEffect(() => {
    if (scrolling) {
      // Once the wallpaper moves, the old frame cannot cover a subsequent thaw.
      setCaptured((frame) => frame && !frame.stale ? { ...frame, stale: true } : frame);
      return;
    }
    if (!rendering) return;
    const optics = lens.current.querySelector('.card-glass-optics');
    let timer;
    let retried = false;
    function capture() {
      if (!document.hidden && copyFrame(optics, snapshot.current)) {
        setCaptured({ revision });
      } else if (!retried) {
        retried = true;
        timer = setTimeout(capture, snapshotDelay);
      } else {
        setCaptured({ revision, failed: true });
      }
    }
    function waitForFrame() {
      clearTimeout(timer);
      if (optics.dataset.drawn !== 'whole') {
        setDrawn(null);
        return;
      }
      setDrawn(revision);
      // A fresh mount owns this marker. Give the fade and entry animations time to finish.
      timer = setTimeout(capture, snapshotDelay);
    }
    // A missing image or WebGL fallback may never produce a whole frame.
    const deadline = setTimeout(() => setCaptured({ revision, failed: true }), drawDeadline);
    const draws = new MutationObserver(waitForFrame);
    draws.observe(optics, { attributes: true, attributeFilter: ['data-drawn'] });
    waitForFrame();
    return () => {
      draws.disconnect();
      clearTimeout(timer);
      clearTimeout(deadline);
    };
  }, [rendering, revision, scrolling]);

  return <div className={`card-glass-lens${ready ? ' is-ready' : ''}`} ref={lens}>
    <canvas className="card-glass-snapshot" ref={snapshot} hidden={!showSnapshot} />
    {rendering && <Glass className="card-glass-optics" aria-hidden="true" key={revision} />}
  </div>;
});

// The page owns the budget, including cards rendered by shared components.
// A portal keeps each layer under the original card contents without wrapping them.
export function CardGlassPage({ children }) {
  const scope = useRef(null);
  const supported = typeof IntersectionObserver === 'function' && typeof ResizeObserver === 'function';
  const [Glass, backdrop] = useCardRefractiveGlass(supported);
  const [view, setView] = useState({ scrolling: false, layers: [] });

  useLayoutEffect(() => {
    const page = scope.current;
    const wallpaper = backdrop?.ref.current;
    if (!Glass || !wallpaper) return;

    const observed = new Set();
    const visible = new Map();
    const mounted = new Map();
    const layoutBoxes = new Set();
    const layoutParents = new Set();
    const layout = page.closest('.app-layer') ?? page;
    const frame = wallpaper.closest('.app-frame');
    const viewport = window.visualViewport;
    let disposed = false;
    let wallpaperFailed = wallpaper.complete && !wallpaper.naturalWidth;
    let nextKey = 0;
    let scrolling = false;
    let areasDirty = false;
    let scrollIdleTimer;
    let scrollFadeTimer;
    let lastScroll;
    wallpaper.setAttribute(backdropAttribute, '');

    function publishLayers() {
      setView({ scrolling, layers: [...mounted.values()].map(({ host, key, revision, live }) => ({ host, key, revision, live })) });
    }

    // Glisse requires the image to contain the entire lens. Keep the lens inside
    // the fixed image even when a card is taller than the viewport or crosses its edge.
    function fitLayers(force = false) {
      if (!mounted.size) return false;
      const image = wallpaper.getBoundingClientRect();
      const fits = [...mounted].map(([card, layer]) => {
        const { host } = layer;
        const box = host.getBoundingClientRect();
        const { offsetWidth, offsetHeight } = host;
        const scaleX = offsetWidth && box.width / offsetWidth || 1;
        const scaleY = offsetHeight && box.height / offsetHeight || 1;
        const lift = card.classList.contains('detail-tile') ? parseFloat(getComputedStyle(card).translate?.split(' ')[1]) || 0 : 0;
        const geometry = [box.left - image.left, box.top - image.top - lift, box.width, box.height, image.width, image.height]
          .map((value) => value.toFixed(2)).join(' ');
        const inset = [
          (image.top - box.top) / scaleY,
          (box.right - image.right) / scaleX,
          (box.bottom - image.bottom) / scaleY,
          (image.left - box.left) / scaleX,
        ].map((gap) => Math.max(0, Math.ceil(gap)));
        return { layer, geometry, inset };
      });
      let changed = false;
      for (const { layer, geometry, inset } of fits) {
        if (!force && !scrolling && geometry === layer.geometry) continue;
        layer.geometry = geometry;
        const value = inset.map((gap) => `${gap}px`).join(' ');
        if (layer.host.style.getPropertyValue(opticsInset) !== value) layer.host.style.setProperty(opticsInset, value);
        layer.host.toggleAttribute('data-clipped', inset.some(Boolean));
        if (scrolling) continue;
        layer.live = !wallpaperFailed;
        layer.revision++;
        changed = true;
      }
      return changed;
    }

    function updateLayout({ rewatch = false, force = false } = {}) {
      areasDirty = visible.size > 0;
      if (rewatch || (!scrolling && visible.size > lensBudget)) syncLayers({ rewatch, force });
      else if (fitLayers(force)) publishLayers();
    }

    function checkLayout() {
      updateLayout();
    }

    function refreshLayers() {
      updateLayout({ force: true });
    }

    function wallpaperChanged(event) {
      wallpaperFailed = event.type === 'error';
      refreshLayers();
    }

    const sizes = new ResizeObserver(checkLayout);
    const positions = new MutationObserver(checkLayout);
    sizes.observe(wallpaper);

    function watchLayoutBoxes() {
      const boxes = new Set();
      layoutParents.clear();
      for (const { host } of mounted.values()) boxes.add(host);
      for (const card of visible.keys()) {
        for (let node = card; node !== layout && node.parentElement; node = node.parentElement) {
          const parent = node.parentElement;
          if (layoutParents.has(parent)) break;
          layoutParents.add(parent);
          // A sibling can move a card without resizing the card itself.
          for (const sibling of parent.children) boxes.add(sibling);
        }
      }
      for (const box of layoutBoxes) if (!boxes.has(box)) sizes.unobserve(box);
      for (const box of boxes) if (!layoutBoxes.has(box)) sizes.observe(box);
      layoutBoxes.clear();
      for (const box of boxes) layoutBoxes.add(box);
      positions.disconnect();
      for (const box of new Set([...boxes, ...layoutParents])) {
        if (box === page || box.matches(layerSelector)) continue;
        positions.observe(box, { attributes: true, attributeFilter: ['class', 'style', 'hidden', 'open'] });
      }
    }

    // A card can grow or move without crossing an intersection threshold.
    // Defer geometry reads until the visible cards actually compete for slots.
    function measureAreas() {
      const left = viewport?.offsetLeft ?? 0;
      const top = viewport?.offsetTop ?? 0;
      const right = left + (viewport?.width ?? window.innerWidth);
      const bottom = top + (viewport?.height ?? window.innerHeight);
      for (const card of visible.keys()) {
        const box = card.getBoundingClientRect();
        const width = Math.max(0, Math.min(right, box.right) - Math.max(left, box.left));
        const height = Math.max(0, Math.min(bottom, box.bottom) - Math.max(top, box.top));
        visible.set(card, width * height);
      }
      areasDirty = false;
    }

    function syncLayers({ rewatch = false, force = false } = {}) {
      const candidates = [...visible.keys()];
      if (candidates.length > lensBudget) {
        if (areasDirty && !scrolling) measureAreas();
        candidates.sort((a, b) => visible.get(b) - visible.get(a));
      }
      const chosen = candidates.slice(0, lensBudget);
      let changed = false;
      for (const [card, layer] of mounted) {
        if (chosen.includes(card)) continue;
        layer.host.remove();
        mounted.delete(card);
        changed = true;
      }
      for (const card of chosen) {
        if (mounted.has(card)) continue;
        const host = document.createElement('div');
        host.className = 'card-glass-layer';
        host.setAttribute('aria-hidden', 'true');
        card.prepend(host);
        mounted.set(card, { host, key: nextKey++, revision: 0, live: !scrolling && !wallpaperFailed });
        changed = true;
      }
      if (changed || rewatch) watchLayoutBoxes();
      if (fitLayers(force) || changed) publishLayers();
    }

    const intersections = new IntersectionObserver((entries) => {
      if (disposed) return;
      let membershipChanged = false;
      for (const { target, isIntersecting, intersectionRect } of entries) {
        if (!observed.has(target)) continue;
        if (visible.has(target) !== isIntersecting) membershipChanged = true;
        if (isIntersecting) visible.set(target, intersectionRect.width * intersectionRect.height);
        else visible.delete(target);
      }
      syncLayers({ rewatch: membershipChanged });
    }, { threshold: [0, 0.25, 0.5, 0.75, 1] });

    function observeCards() {
      const cards = new Set([...page.querySelectorAll(cardSelector)].filter((card) => !card.closest(overlaySelector)));
      for (const card of observed) {
        if (cards.has(card)) continue;
        intersections.unobserve(card);
        card.removeAttribute('data-card-glass');
        observed.delete(card);
        visible.delete(card);
      }
      for (const card of cards) {
        if (observed.has(card)) continue;
        observed.add(card);
        card.setAttribute('data-card-glass', '');
        intersections.observe(card);
      }
      updateLayout({ rewatch: true });
    }

    const hasCard = (node) => node instanceof Element && (node.matches(cardSelector) || node.querySelector(cardSelector));
    const changes = new MutationObserver((records) => {
      const edits = records.map(({ target, addedNodes, removedNodes }) => ({ target, nodes: [...addedNodes, ...removedNodes] }));
      if (edits.some(({ nodes }) => nodes.some(hasCard))) observeCards();
      else if (edits.some(({ target, nodes }) => layoutParents.has(target) &&
        nodes.some((node) => node instanceof Element && !node.matches(layerSelector)))) {
        updateLayout({ rewatch: true });
      }
    });
    changes.observe(layout, { childList: true, subtree: true });
    observeCards();

    let opacity = frame?.style.getPropertyValue('--overlay-opacity');
    let theme = document.documentElement.dataset.theme;
    const appearance = new MutationObserver(() => {
      const next = frame?.style.getPropertyValue('--overlay-opacity');
      if (next === opacity && theme === document.documentElement.dataset.theme) return;
      opacity = next;
      theme = document.documentElement.dataset.theme;
      refreshLayers();
    });
    appearance.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
    if (frame) appearance.observe(frame, { attributes: true, attributeFilter: ['style'] });

    function settleScroll() {
      clearTimeout(scrollIdleTimer);
      clearTimeout(scrollFadeTimer);
      scrolling = false;
      if (mounted.size) refreshLayers();
      else publishLayers();
    }

    function fadeLenses() {
      if (!scrolling) {
        scrolling = true;
        publishLayers();
        scrollFadeTimer = setTimeout(() => {
          for (const layer of mounted.values()) layer.live = false;
          publishLayers();
        }, scrollFadeOut);
      }
      lastScroll = performance.now();
      clearTimeout(scrollIdleTimer);
      scrollIdleTimer = setTimeout(settleScroll, scrollIdleDelay);
    }

    function onScrollEnd() {
      if (scrolling && performance.now() - lastScroll >= scrollIdleDelay) settleScroll();
    }

    function onScroll(event) {
      // Captured scroll events from independent containers do not move the page.
      if (event.target !== document && event.target !== event.currentTarget) return;
      fadeLenses();
      fitLayers();
    }

    let resolution;
    function watchResolution() {
      resolution?.removeEventListener('change', watchResolution);
      resolution = window.matchMedia(`(resolution: ${window.devicePixelRatio}dppx)`);
      resolution.addEventListener('change', watchResolution);
      refreshLayers();
    }
    watchResolution();

    window.addEventListener('scroll', onScroll, { capture: true, passive: true });
    window.addEventListener('scrollend', onScrollEnd, true);
    window.addEventListener('resize', refreshLayers);
    viewport?.addEventListener('resize', refreshLayers);
    viewport?.addEventListener('scroll', onScroll, { passive: true });
    viewport?.addEventListener('scrollend', onScrollEnd);
    wallpaper.addEventListener('load', wallpaperChanged);
    wallpaper.addEventListener('error', wallpaperChanged);
    page.addEventListener('animationend', checkLayout);

    return () => {
      disposed = true;
      changes.disconnect();
      appearance.disconnect();
      positions.disconnect();
      intersections.disconnect();
      intersections.takeRecords();
      sizes.disconnect();
      resolution.removeEventListener('change', watchResolution);
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('scrollend', onScrollEnd, true);
      window.removeEventListener('resize', refreshLayers);
      viewport?.removeEventListener('resize', refreshLayers);
      viewport?.removeEventListener('scroll', onScroll);
      viewport?.removeEventListener('scrollend', onScrollEnd);
      wallpaper.removeEventListener('load', wallpaperChanged);
      wallpaper.removeEventListener('error', wallpaperChanged);
      page.removeEventListener('animationend', checkLayout);
      clearTimeout(scrollIdleTimer);
      clearTimeout(scrollFadeTimer);
      for (const card of observed) card.removeAttribute('data-card-glass');
      for (const { host } of mounted.values()) host.remove();
      setView({ scrolling: false, layers: [] });
      wallpaper.removeAttribute(backdropAttribute);
    };
  }, [Glass, backdrop]);

  return <div className={`card-glass-page${view.scrolling ? ' is-scrolling' : ''}`} ref={scope}>
    {children}
    {Glass && view.layers.map(({ host, key, revision, live }) =>
      createPortal(<CardGlass Glass={Glass} revision={revision} live={live} scrolling={view.scrolling} />, host, key))}
  </div>;
}
