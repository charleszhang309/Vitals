import { animate, spring } from 'framer-motion';
import { useEffectEvent, useLayoutEffect, useRef, useState } from 'react';

const geometry = { type: 'spring', stiffness: 380, damping: 36, mass: 0.9 };
const ease = 'cubic-bezier(.32,.72,0,1)';
const identity = 'translateY(0px) scale(1)';
const fullClip = 'inset(0px 0px 0px 0px round 0px)';
const mix = (a, b, progress) => a + (b - a) * progress;

// Sample Framer's physical spring once per timeline, then hand the keyframes to
// the compositor. Normalize at the handoff so the last pixel matches the real card.
function springFrames(duration, draw) {
  const generator = spring({ ...geometry, keyframes: [0, 1], restDelta: 0.0001 });
  const end = generator.next(duration).value;
  const steps = Math.ceil(duration / 8);
  return Array.from({ length: steps + 1 }, (_, i) => draw(generator.next(duration * i / steps).value / end));
}

function rectOf(node) {
  if (!node?.isConnected) return null;
  const rect = node.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const snap = value => Math.round(value * dpr) / dpr;
  const left = snap(rect.left), top = snap(rect.top);
  const right = snap(rect.right), bottom = snap(rect.bottom);
  if (!(right > left && bottom > top)) return null;
  return { left, top, right, bottom, width: right - left, height: bottom - top };
}

function visibleTarget(card, target, rect, dialog, viewport) {
  if (!rect || rect.left < viewport.left || rect.top < viewport.top ||
      rect.right > viewport.right || rect.bottom > viewport.bottom) return false;
  if (card.closest('[hidden], [inert]') || getComputedStyle(target).visibility === 'hidden' ||
      card.checkVisibility?.({ opacityProperty: true, visibilityProperty: true }) === false) return false;
  const x = (rect.left + rect.right) / 2, y = (rect.top + rect.bottom) / 2;
  const hit = document.elementsFromPoint?.(x, y).find(node =>
    !dialog.contains(node) && node !== document.documentElement && node !== document.body);
  if (hit && !card.contains(hit) && !hit.contains(card)) return false;
  // A modal makes the page inert. Some browsers omit it entirely from hit tests.
  // Check top-layer surfaces and the sticky page header in that case as well.
  const overlays = document.querySelectorAll('dialog[open], [popover], .app-header, .focus-toast, .download-toast');
  return !Array.from(overlays).some(node => {
    if (node === dialog || node.contains(card)) return false;
    const box = node.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && box.left < rect.right && rect.left < box.right &&
      box.top < rect.bottom && rect.top < box.bottom;
  });
}

export function shouldDismiss(distance, height, velocity) {
  return distance > height * 0.25 || (distance > 0 && velocity > 800);
}

export function dragFrame(distance, height) {
  const progress = Math.min(1, distance / Math.max(1, height));
  return { transform: `translateY(${distance}px) scale(${1 - 0.08 * progress})`,
    clipPath: `inset(0px 0px 0px 0px round ${28 * progress}px)`, opacity: 1 - 0.4 * progress,
    stretch: 1 + 0.2 * progress };
}

export function runPlayerTransition({ dialog, opener, origin, opening, reduced, previous, done }) {
  const body = dialog.querySelector('.modal-body');
  const backdrop = body.querySelector('.now-backdrop');
  const art = body.querySelector('.now-stage .media-cover');
  const card = opener?.closest('[data-player-card]');
  const target = origin === 'today' ? card : card?.querySelector('.media-cover');
  const viewport = (!reduced && rectOf(dialog)) || { top: 0, left: 0, right: innerWidth, bottom: innerHeight, height: innerHeight };
  const measuredHome = !reduced && rectOf(target);
  // An interrupted Today press is a temporary transform on the actual card.
  const pressing = measuredHome && previous?.pressedCard === target && getComputedStyle(target).transform !== 'none';
  const home = pressing ? previous.home : measuredHome;
  // On a release these are the actual dragged bounds, including any spring-back in flight.
  const flying = dialog.querySelector('.now-flying-cover');
  const artwork = !reduced && origin === 'control' && rectOf(flying ?? art);
  const glyphRect = artwork && rectOf((flying ?? art).querySelector('[data-cover-glyph]'));
  const homeGlyph = glyphRect && rectOf(target?.querySelector('[data-cover-glyph]'));
  const currentBody = getComputedStyle(body);
  const startTransform = currentBody.transform === 'none' ? identity : currentBody.transform || identity;
  const startClip = currentBody.clipPath === 'none' ? fullClip : currentBody.clipPath || fullClip;
  const startOpacity = getComputedStyle(backdrop).opacity || 1;
  const radius = node => parseFloat(getComputedStyle(node).borderTopLeftRadius) || 0;
  const artStyle = art && getComputedStyle(art);
  const artRadius = artwork ? radius(art) * (artwork.width / (parseFloat(artStyle.width) || artwork.width)) : 0;
  const homeRadius = home ? radius(target) : 0;
  const glassColor = origin === 'today' && home ? getComputedStyle(card).backgroundColor : null;
  const measurable = home && visibleTarget(card, target, home, dialog, viewport);
  const variant = reduced ? 'fade' : measurable && (origin === 'today' || artwork) ? origin : 'fallback';
  const duration = { control: 420, today: 440, fallback: 280, fade: 150 }[variant];
  const content = [...body.querySelectorAll(':scope > .modal-header, :scope > .now-stage, :scope > .now-footer, :scope > .now-command-feedback')];
  const contentOpacity = previous ? getComputedStyle(content[0]).opacity : 1;
  const bodyOpacity = previous ? getComputedStyle(body).opacity : 1;
  const artPaint = artStyle && { background: artStyle.background, color: artStyle.color, boxShadow: artStyle.boxShadow };
  // Cancelling the Today opening removes its clip and independent layer fades.
  // Hold that exact painted frame while the fallback moves the whole body away.
  const interruptedToday = !opening && variant === 'fallback' && previous?.pressedCard;
  const heldLayers = interruptedToday ? [backdrop, body.querySelector('.now-backdrop-home'), ...content].map(node => {
    const style = getComputedStyle(node);
    return [node, { opacity: style.opacity, transform: style.transform }];
  }) : [];
  previous?.cancel();
  const animations = [];
  const restore = [];
  let timer;
  function play(node, frames, time, delay = 0, easing = ease, fill = 'both') {
    const animation = node?.animate?.(frames, { duration: time, delay, easing, fill });
    if (animation) animations.push(animation);
    return animation;
  }
  function hide(node) {
    const old = node.style.opacity;
    node.style.opacity = '0';
    restore.push(() => { node.style.opacity = old; });
  }
  function fade(node, from, to, time, delay = 0) {
    play(node, [{ opacity: from }, { opacity: to }], time, delay);
  }
  dialog.dataset.playerVariant = variant;
  dialog.dataset.playerPhase = opening ? 'opening' : 'closing';
  for (const node of body.querySelectorAll('.now-stage, .now-footer, .now-session')) {
    node.setAttribute('inert', '');
    restore.push(() => node.removeAttribute('inert'));
  }
  if (variant === 'fade' || variant === 'fallback') {
    const offset = `translateY(${viewport.height * 0.4}px) ${opening ? identity : startTransform}`;
    const hidden = { opacity: 0, ...(reduced ? {} : { transform: offset }) };
    const shown = { opacity: opening ? 1 : bodyOpacity, ...(reduced ? {} : { transform: opening ? identity : startTransform }) };
    if (interruptedToday) {
      shown.clipPath = hidden.clipPath = startClip;
      for (const [node, frame] of heldLayers) play(node, [frame, frame], duration);
    }
    play(body, opening ? [hidden, shown] : [shown, hidden], duration);
  } else if (variant === 'control') {
    const clone = document.createElement('div');
    clone.className = 'now-flying-cover';
    clone.setAttribute('aria-hidden', 'true');
    const image = art.cloneNode(true);
    const glyph = image.querySelector('[data-cover-glyph]');
    if (glyph && glyphRect) Object.assign(glyph.style, { width: glyphRect.width + 'px', height: glyphRect.height + 'px' });
    image.querySelector('[data-glisse-backdrop]')?.removeAttribute('data-glisse-backdrop');
    Object.assign(image.style, { background: artPaint.background, color: artPaint.color, opacity: '1' });
    clone.appendChild(image);
    Object.assign(clone.style, { left: artwork.left - viewport.left + 'px', top: artwork.top - viewport.top + 'px',
      width: artwork.width + 'px', height: artwork.height + 'px', borderRadius: artRadius + 'px', boxShadow: artPaint.boxShadow });
    dialog.appendChild(clone);
    restore.push(() => clone.remove());
    hide(target);
    hide(art);
    const lift = opening ? 1.03 : 1;
    const glyphWidthRatio = homeGlyph ? homeGlyph.width / glyphRect.width : 1;
    const glyphHeightRatio = homeGlyph ? homeGlyph.height / glyphRect.height : 1;
    function flip(progress, press = lift) {
      const width = mix(artwork.width, home.width * press, progress);
      const height = mix(artwork.height, home.height * press, progress);
      const x = (home.left - artwork.left - home.width * (press - 1) / 2) * progress;
      const y = (home.top - artwork.top - home.height * (press - 1) / 2) * progress;
      const sx = width / artwork.width, sy = height / artwork.height;
      const r = mix(artRadius, homeRadius * press, progress);
      return { transform: `translate(${x}px,${y}px) scale(${sx},${sy})`,
        glyphTransform: glyph && `scale(${mix(1, glyphWidthRatio, progress) / sx},${mix(1, glyphHeightRatio, progress) / sy})`,
        clipPath: `inset(0px round ${r / sx}px / ${r / sy}px)` };
    }
    const feedback = opening ? 80 : 0;
    function fly(frames, time, delay, easing, fill) {
      play(clone, frames.map(({ transform }) => ({ transform })), time, delay, easing, fill);
      play(image, frames.map(({ clipPath }) => ({ clipPath })), time, delay, easing, fill);
      if (glyph) play(glyph, frames.map(({ glyphTransform }) => ({ transform: glyphTransform })), time, delay, easing, fill);
    }
    if (opening) fly([flip(1, 1), flip(1)], feedback, 0, ease, 'both');
    fly(springFrames(duration - feedback, p => flip(opening ? 1 - p : p)),
      duration - feedback, feedback, 'linear', opening ? 'forwards' : 'both');
    for (const node of content) {
      const hidden = { opacity: 0, transform: 'translateY(12px)' };
      const shown = { opacity: opening ? 1 : contentOpacity, transform: 'translateY(0px)' };
      play(node, opening ? [hidden, shown] : [shown, hidden], opening ? 200 : 120, opening ? 220 : 0);
    }
    fade(backdrop, opening ? 0 : startOpacity, opening ? 1 : 0, 300, opening ? 0 : 60);
    fade(backdrop.querySelector('.now-ambient'), opening ? 0 : 0.78, opening ? 0.78 : 0, 300, opening ? 0 : 60);
    fade(backdrop.querySelector('.now-sharp-art'), opening ? 0.78 : 0, opening ? 0 : 0.78, 300, opening ? 0 : 60);
    const details = card.querySelector('.player-details');
    const hidden = { opacity: 0, transform: 'translateY(4px)' };
    const shown = { opacity: 1, transform: 'translateY(0px)' };
    play(details, opening ? [shown, hidden] : [hidden, shown], 120, opening ? 0 : 300);
  } else {
    const feedback = opening ? 80 : 0;
    const press = opening ? 0.98 : 1;
    const glass = body.querySelector('.now-backdrop-home');
    glass.style.backgroundColor = glassColor;
    play(glass, opening ? [{ opacity: 1 }, { opacity: 0 }] :
      [{ opacity: 0 }, { opacity: 1, offset: 0.8 }, { opacity: 0 }], opening ? 200 : 240, opening ? 0 : 200);
    function cardClip(scale) {
      const dx = home.width * (1 - scale) / 2, dy = home.height * (1 - scale) / 2;
      return `inset(${home.top - viewport.top + dy}px ${viewport.right - home.right + dx}px ${viewport.bottom - home.bottom + dy}px ${home.left - viewport.left + dx}px round ${homeRadius * scale}px)`;
    }
    if (opening) {
      play(card, [{ transform: 'scale(1)' }, { transform: 'scale(.98)' }], feedback, 0, ease, 'none');
      play(body, [{ clipPath: cardClip(1) }, { clipPath: cardClip(press) }], feedback, 0, ease, 'both');
    }
    // Bake the spring as offsets in a linear easing; WAAPI interpolates the actual
    // CSS matrices/insets, including a partially dragged or interrupted start.
    const time = duration - feedback;
    const curve = springFrames(time, p => p);
    const springEase = `linear(${curve.join(',')})`;
    const from = { clipPath: opening ? cardClip(press) : startClip, transform: opening ? identity : startTransform };
    const to = { clipPath: opening ? fullClip : cardClip(1), transform: identity };
    const legacyEasing = window.CSS?.supports('animation-timing-function', springEase) === false;
    const surface = play(body, [from, to], time, feedback, legacyEasing ? 'linear' : springEase, opening ? 'forwards' : 'both');
    if (legacyEasing && surface) {
      // Older WebKit supports inset interpolation but lacks CSS linear() easing.
      surface.pause();
      const driver = animate(0, 1, { ...geometry, delay: feedback / 1000,
        onUpdate: p => { surface.currentTime = feedback + time * p; } });
      restore.push(() => driver.stop());
    }
    const hidden = { opacity: 0, transform: opening ? 'scale(1.02)' : 'scale(.98)' };
    const shown = { opacity: opening ? 1 : contentOpacity, transform: 'scale(1)' };
    for (const node of content) play(node, opening ? [hidden, shown] : [shown, hidden], opening ? 200 : 140, opening ? 240 : 0);
    fade(backdrop, opening ? 0 : startOpacity, opening ? 1 : 0, opening ? 200 : 240, opening ? 0 : 200);
    for (const node of card.children) {
      if (opening) fade(node, 1, 0, 80);
      else {
        // The last 40ms belong to the card, after the modal has handed it back.
        const reveal = node.animate?.([{ opacity: 0 }, { opacity: 1 }], { duration: 120, delay: 360, easing: ease, fill: 'backwards' });
        if (reveal) restore.push(() => { if (!completed) reveal.cancel(); });
      }
    }
  }
  let completed = false;
  function cancel() {
    clearTimeout(timer);
    animations.forEach(animation => animation.cancel());
    restore.splice(0).forEach(clean => clean());
    delete dialog.dataset.playerVariant;
    delete dialog.dataset.playerPhase;
  }
  timer = setTimeout(() => {
    completed = true;
    if (opening) cancel();
    done();
  }, duration);
  return { cancel, home, pressedCard: opening && variant === 'today' ? card : null };
}

export function usePlayerMotion({ origin, opener, open, onClose, onExited }) {
  const grab = useRef(null);
  const timeline = useRef(null);
  const rebound = useRef(null);
  const [moving, setMoving] = useState(Boolean(origin));
  const [entered, setEntered] = useState(!origin);
  const close = useEffectEvent(() => onClose?.());
  const exited = useEffectEvent(() => onExited?.());
  const reduced = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  useLayoutEffect(() => {
    if (!origin) return;
    const dialog = grab.current.closest('dialog');
    rebound.current?.stop();
    setMoving(true);
    timeline.current = runPlayerTransition({ dialog, origin, opener, opening: open,
      previous: timeline.current, reduced: reduced(), done() {
        if (open) {
          timeline.current = null;
          setEntered(true);
          setMoving(false);
        } else exited();
      } });
  }, [open, origin, opener]);

  useLayoutEffect(() => {
    const dialog = grab.current.closest('dialog');
    const body = dialog.querySelector('.modal-body');
    const backdrop = body.querySelector('.now-backdrop');
    let pointer, suppressClick = false, distance = 0;
    function paint(value, height) {
      distance = value;
      const frame = dragFrame(value, height);
      body.style.transform = frame.transform;
      body.style.clipPath = frame.clipPath;
      backdrop.style.opacity = frame.opacity;
      body.style.setProperty('--grab-stretch', frame.stretch);
    }
    function rest() {
      distance = 0;
      body.style.removeProperty('transform');
      body.style.removeProperty('clip-path');
      body.style.removeProperty('--grab-stretch');
      backdrop.style.removeProperty('opacity');
      setMoving(false);
    }
    function down(event) {
      suppressClick = false;
      if (timeline.current || pointer || event.isPrimary === false || event.button > 0 ||
          !Number.isFinite(event.clientY)) return;
      if (!event.target.closest('.now-grab, .now-phone-landscape .modal-header')) return;
      rebound.current?.stop();
      const height = dialog.getBoundingClientRect().height || window.innerHeight;
      pointer = { id: event.pointerId, x: event.clientX, start: event.clientY - distance, height,
        y: event.clientY, time: event.timeStamp, velocity: 0, dragged: distance > 0, reduced: reduced() };
      event.target.setPointerCapture?.(event.pointerId);
    }
    function move(event) {
      if (timeline.current) pointer = null;
      if (!pointer || pointer.id !== event.pointerId) return;
      const dy = Math.max(0, event.clientY - pointer.start);
      if (!pointer.dragged && (dy < 4 || dy <= Math.abs(event.clientX - pointer.x))) return;
      if (!pointer.dragged) setMoving(true);
      pointer.dragged = true;
      if (event.clientY !== pointer.y) {
        pointer.velocity = (event.clientY - pointer.y) * 1000 / Math.max(1, event.timeStamp - pointer.time);
        pointer.time = event.timeStamp;
        pointer.y = event.clientY;
      }
      if (!pointer.reduced) paint(dy, pointer.height);
    }
    function release(event) {
      if (timeline.current) pointer = null;
      if (!pointer || pointer.id !== event.pointerId) return;
      const cancelled = event.type === 'pointercancel' || event.type === 'lostpointercapture';
      if (!cancelled) move(event);
      const gesture = pointer;
      pointer = null;
      if (!gesture.dragged) return;
      suppressClick = true;
      const velocity = event.timeStamp - gesture.time > 90 ? 0 : gesture.velocity;
      if (!cancelled && shouldDismiss(event.clientY - gesture.start, gesture.height, velocity)) {
        close();
      } else if (gesture.reduced) rest();
      else rebound.current = animate(distance, 0, { ...geometry,
        onUpdate: value => paint(Math.max(0, value), gesture.height), onComplete: rest });
    }
    function block(event) {
      const duplicate = event.type === 'click' && suppressClick && event.detail > 0;
      if (event.type === 'click') suppressClick = false;
      const closeAction = event.target.closest('.modal-close') && event.key !== 'Tab';
      if (!duplicate && (!timeline.current || event.key === 'Escape' || closeAction)) return;
      if (event.key === 'Tab') grab.current.focus({ preventScroll: true });
      event.preventDefault();
      event.stopPropagation();
    }
    dialog.addEventListener('pointerdown', down);
    dialog.addEventListener('pointermove', move);
    const endEvents = ['pointerup', 'pointercancel', 'lostpointercapture'];
    endEvents.forEach(name => dialog.addEventListener(name, release));
    const blockedEvents = ['click', 'keydown', 'pointerdown', 'input', 'change', 'wheel'];
    blockedEvents.forEach(name => dialog.addEventListener(name, block, { capture: true, passive: false }));
    return () => {
      timeline.current?.cancel();
      timeline.current = null;
      rebound.current?.stop();
      dialog.removeEventListener('pointerdown', down);
      dialog.removeEventListener('pointermove', move);
      endEvents.forEach(name => dialog.removeEventListener(name, release));
      blockedEvents.forEach(name => dialog.removeEventListener(name, block, true));
    };
  }, []);
  return { grab, moving, entered };
}
