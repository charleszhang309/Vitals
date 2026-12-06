import { memo, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useCardRefractiveGlass } from './glassEffect.jsx';

const lensBudget = 8;
const scrollIdleDelay = 200;
const backdropAttribute = 'data-glisse-backdrop';
const cardSelector = '.surface:not(.scratch-clipboard-toast)';
const overlaySelector = 'dialog, [role="dialog"], [popover]';
const opticsInset = '--card-glass-optics-inset';

const CardGlass = memo(function CardGlass({ Glass }) {
  return <div className="card-glass-lens"><Glass className="card-glass-optics" aria-hidden="true" /></div>;
});

// The page owns the budget, including cards rendered by shared components.
// A portal keeps each layer under the original card contents without wrapping them.
export function CardGlassPage({ children }) {
  const scope = useRef(null);
  const supported = typeof IntersectionObserver === 'function' && typeof ResizeObserver === 'function';
  const [Glass, backdrop] = useCardRefractiveGlass(supported);
  const [layers, setLayers] = useState([]);

  useLayoutEffect(() => {
    const page = scope.current;
    const wallpaper = backdrop?.ref.current;
    if (!Glass || !wallpaper) return;

    const observed = new Set();
    const visible = new Set();
    const mounted = new Map();
    let nextKey = 0;
    wallpaper.setAttribute(backdropAttribute, '');

    // Glisse requires the image to contain the entire lens. Keep the lens inside
    // the fixed image even when a card is taller than the viewport or crosses its edge.
    function fitLayers() {
      if (!mounted.size) return;
      const image = wallpaper.getBoundingClientRect();
      const fits = [...mounted.values()].map(({ host }) => {
        const box = host.getBoundingClientRect();
        const { offsetWidth, offsetHeight } = host;
        const scaleX = offsetWidth && box.width / offsetWidth || 1;
        const scaleY = offsetHeight && box.height / offsetHeight || 1;
        const inset = [
          (image.top - box.top) / scaleY,
          (box.right - image.right) / scaleX,
          (box.bottom - image.bottom) / scaleY,
          (image.left - box.left) / scaleX,
        ].map((gap) => `${Math.max(0, Math.ceil(gap))}px`).join(' ');
        return { host, inset };
      });
      for (const { host, inset } of fits) {
        if (host.style.getPropertyValue(opticsInset) !== inset) host.style.setProperty(opticsInset, inset);
      }
    }

    const sizes = new ResizeObserver(fitLayers);
    sizes.observe(wallpaper);

    function syncLayers() {
      const chosen = [...visible].slice(0, lensBudget);
      let changed = false;
      for (const [card, layer] of mounted) {
        if (chosen.includes(card)) continue;
        sizes.unobserve(layer.host);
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
        sizes.observe(host);
        mounted.set(card, { host, key: nextKey++ });
        changed = true;
      }
      fitLayers();
      if (!changed) return;
      setLayers([...mounted.values()]);
    }

    const intersections = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        if (!observed.has(target)) continue;
        if (isIntersecting) visible.add(target);
        else visible.delete(target);
      }
      syncLayers();
    });

    function observeCards() {
      const cards = new Set([...page.querySelectorAll(cardSelector)].filter((card) => !card.closest(overlaySelector)));
      for (const card of observed) {
        if (cards.has(card)) continue;
        intersections.unobserve(card);
        observed.delete(card);
        visible.delete(card);
      }
      for (const card of cards) {
        if (observed.has(card)) continue;
        observed.add(card);
        intersections.observe(card);
      }
      syncLayers();
    }

    const hasCard = (node) => node instanceof Element && (node.matches(cardSelector) || node.querySelector(cardSelector));
    const changes = new MutationObserver((records) => {
      if (records.some(({ addedNodes, removedNodes }) => [...addedNodes, ...removedNodes].some(hasCard))) observeCards();
    });
    changes.observe(page, { childList: true, subtree: true });
    observeCards();

    let scrollIdleTimer;
    function fadeLenses() {
      if (scrollIdleTimer === undefined) page.classList.add('is-scrolling');
      else clearTimeout(scrollIdleTimer);
      scrollIdleTimer = setTimeout(() => {
        page.classList.remove('is-scrolling');
        scrollIdleTimer = undefined;
      }, scrollIdleDelay);
    }

    function onScroll() {
      fadeLenses();
      fitLayers();
    }

    const viewport = window.visualViewport;
    window.addEventListener('scroll', onScroll, { capture: true, passive: true });
    window.addEventListener('touchmove', fadeLenses, { passive: true });
    window.addEventListener('wheel', fadeLenses, { passive: true });
    window.addEventListener('resize', fitLayers);
    viewport?.addEventListener('resize', fitLayers);
    viewport?.addEventListener('scroll', onScroll, { passive: true });

    return () => {
      changes.disconnect();
      intersections.disconnect();
      sizes.disconnect();
      observed.clear();
      visible.clear();
      window.removeEventListener('scroll', onScroll, true);
      window.removeEventListener('touchmove', fadeLenses);
      window.removeEventListener('wheel', fadeLenses);
      window.removeEventListener('resize', fitLayers);
      viewport?.removeEventListener('resize', fitLayers);
      viewport?.removeEventListener('scroll', onScroll);
      clearTimeout(scrollIdleTimer);
      page.classList.remove('is-scrolling');
      for (const { host } of mounted.values()) host.remove();
      mounted.clear();
      setLayers([]);
      wallpaper.removeAttribute(backdropAttribute);
    };
  }, [Glass, backdrop]);

  return <div className="card-glass-page" ref={scope}>
    {children}
    {Glass && layers.map(({ host, key }) => createPortal(<CardGlass Glass={Glass} />, host, key))}
  </div>;
}
