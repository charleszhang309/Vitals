import { memo, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useCardRefractiveGlass } from './glassEffect.jsx';

const lensBudget = 8;
const idleDelay = 250;
const backdropAttribute = 'data-glisse-backdrop';
const cardSelector = '.surface:not(.scratch-clipboard-toast)';
const overlaySelector = 'dialog, [role="dialog"], [popover]';
const pointerEvents = ['pointerover', 'pointerout', 'pointermove', 'pointerdown', 'pointerup', 'pointercancel'];

const CardGlass = memo(function CardGlass({ Glass }) {
  return <Glass className="card-glass-optics" aria-hidden="true" />;
});

// The page owns the budget, including cards rendered by shared components.
// A portal keeps each layer under the original card contents without wrapping them.
export function CardGlassPage({ children }) {
  const scope = useRef(null);
  const supported = typeof IntersectionObserver === 'function' && typeof ResizeObserver === 'function';
  const [Glass, backdrop] = useCardRefractiveGlass(supported);
  const [layers, setLayers] = useState([]);
  const [moving, setMoving] = useState(false);

  useLayoutEffect(() => {
    const page = scope.current;
    const wallpaper = backdrop?.ref.current;
    if (!Glass || !wallpaper) return;

    const observed = new Set();
    const visible = new Set();
    const mounted = new Map();
    let nextKey = 0;
    let idleTimer;

    function frost() {
      clearTimeout(idleTimer);
      wallpaper.removeAttribute(backdropAttribute);
      setMoving(false);
    }

    function wake() {
      if (!mounted.size) return;
      if (!wallpaper.hasAttribute(backdropAttribute)) {
        wallpaper.setAttribute(backdropAttribute, '');
        setMoving(true);
      }
      clearTimeout(idleTimer);
      idleTimer = setTimeout(frost, idleDelay);
    }

    function syncLayers() {
      const chosen = [...visible].slice(0, lensBudget);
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
        mounted.set(card, { host, key: nextKey++ });
        changed = true;
      }
      if (!changed) return;
      setLayers([...mounted.values()]);
      if (mounted.size) wake();
      else frost();
    }

    const intersections = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        if (!observed.has(target)) continue;
        if (isIntersecting) visible.add(target);
        else visible.delete(target);
      }
      syncLayers();
    }, { rootMargin: '80px 0px' });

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

    function pointerActivity({ target }) {
      if (target instanceof Element && !target.closest(overlaySelector) && mounted.has(target.closest(cardSelector))) wake();
    }

    const viewport = window.visualViewport;
    window.addEventListener('scroll', wake, { capture: true, passive: true });
    window.addEventListener('resize', wake);
    viewport?.addEventListener('resize', wake);
    viewport?.addEventListener('scroll', wake);
    for (const event of pointerEvents) page.addEventListener(event, pointerActivity, { passive: true });

    return () => {
      changes.disconnect();
      intersections.disconnect();
      observed.clear();
      visible.clear();
      window.removeEventListener('scroll', wake, true);
      window.removeEventListener('resize', wake);
      viewport?.removeEventListener('resize', wake);
      viewport?.removeEventListener('scroll', wake);
      for (const event of pointerEvents) page.removeEventListener(event, pointerActivity);
      for (const { host } of mounted.values()) host.remove();
      mounted.clear();
      setLayers([]);
      frost();
    };
  }, [Glass, backdrop]);

  return <div className="card-glass-page" ref={scope}>
    {children}
    {/* Glisse releases its renderer on unmount. The layer supplies CSS frost while idle. */}
    {Glass && moving && layers.map(({ host, key }) => createPortal(<CardGlass Glass={Glass} />, host, key))}
  </div>;
}
