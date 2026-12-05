import { useCallback, useEffect, useRef, useState } from 'react';
import { request, sendJson } from './api.js';

const root = '/api/deck/scene';
const busyDetail = '该设备正在执行 Deck 动作';
const wait = (ms, signal) => new Promise((resolve) => {
  if (signal.aborted) { resolve(); return; }
  const timer = setTimeout(done, ms);
  signal.addEventListener('abort', done, { once: true });
  function done() {
    clearTimeout(timer);
    signal.removeEventListener('abort', done);
    resolve();
  }
});

export default function useDeckScene(target, revision, enabled, onComplete, onError, onStale, scenes) {
  const [active, setActive] = useState(null);
  const [failedRead, setFailedRead] = useState(null);
  const session = useRef(null);
  const current = useRef(null);
  current.current = { target, revision, enabled, onComplete, onError, onStale, scenes };

  const refresh = useCallback(async (state = session.current, followPending = true) => {
    if (!state || state.revision == null || state.controller.signal.aborted) return null;
    const { signal } = state.controller;
    const read = ++state.read;
    const { revision, version } = state;
    const target = state.target;
    if (!state.active) setFailedRead(null);
    const deadline = Date.now() + 20_000;
    let value;
    do {
      value = await request(`${root}/active?target=${encodeURIComponent(target)}`, { signal, timeoutMs: 4000 })
        .catch(() => null);
      if (signal.aborted || read !== state.read || version !== state.version) return null;
      if (!value?.pending) break;
      if (!followPending && state.flight) return value;
      state.active = null;
      setActive(null);
      await wait(500, signal);
    } while (!signal.aborted && Date.now() < deadline && read === state.read && version === state.version);
    if (signal.aborted || read !== state.read || version !== state.version) return null;
    if (value?.pending || value?.revision !== revision || value.target !== target ||
        typeof value.generation !== 'string' || !value.generation ||
        (value.scene !== null && !current.current.scenes?.some((scene) => scene.id === value.scene))) {
      if (!state.active) setFailedRead({ target, revision });
      return null;
    }
    if (state.lastGeneration && state.lastGeneration !== value.generation && !state.flight) current.current.onStale();
    state.active = value;
    state.lastGeneration = value.generation;
    setActive({ target, revision, scene: value.scene, generation: value.generation });
    return value;
  }, []);

  useEffect(() => {
    const state = { target, controller: new AbortController(), active: null, read: 0, version: 0, intent: 0 };
    session.current = state;
    return () => state.controller.abort();
  }, [target]);

  useEffect(() => {
    // A layout revision is global. A save on another profile can leave this target's transition running.
    const state = session.current;
    state.revision = revision;
    state.version += 1;
    state.active = null;
    setActive(null);
    state.initial = refresh(state, !state.flight);
  }, [target, revision, refresh]);

  const transition = useCallback(async (scene, intent, manual) => {
    const state = session.current;
    const { target, revision, enabled } = current.current;
    if (!enabled || !scene || !state || state.target !== target || state.revision !== revision) return;
    const { signal } = state.controller;
    const sameIntent = () => !signal.aborted && state.intent === intent &&
      current.current.enabled && current.current.target === target;
    const stillEligible = () => sameIntent() && current.current.revision === revision;
    if (!state.active) {
      await state.initial;
      if (!state.active && stillEligible()) await refresh(state).catch(() => {});
      if (!state.active) {
        if (manual && stillEligible()) state.deferred = { scene, revision, intent };
        return;
      }
    }
    if (!stillEligible() || scene === state.active.scene) return;
    const expected = state.active.generation;
    const body = { target, revision, scene, expected_generation: expected };
    const send = () => sendJson('POST', `${root}/activate${manual ? '?manual=true' : ''}`, body, { signal });
    try {
      let result;
      try {
        result = await send();
      } catch (error) {
        if (error.status !== 409 || !['busy', busyDetail].includes(error.detail)) throw error;
        await wait(500, signal);
        if (!stillEligible()) return;
        result = await send();
      }
      if (signal.aborted) return;
      if (result.status === 'pending' || state.revision !== revision) {
        const deadline = Date.now() + 20_000;
        while (!signal.aborted && Date.now() < deadline) {
          await wait(500, signal);
          const value = await refresh(state, false).catch(() => null);
          if (!value || value.pending) continue;
          const completed = result.status === 'pending' ? value.generation !== expected : value.generation === result.generation;
          if (!result.noop && completed && value.scene === scene && value.device === result.device &&
              state.reported !== value.generation && sameIntent()) {
            state.reported = value.generation;
            await current.current.onComplete(value);
          }
          break;
        }
      } else if (state.active?.generation === expected || state.active?.generation === result.generation) {
        state.version += 1;
        state.active = result;
        state.lastGeneration = result.generation;
        setActive({ target, revision, scene: result.scene, generation: result.generation });
        if (!result.noop && state.reported !== result.generation) {
          state.reported = result.generation;
          if (current.current.enabled) await current.current.onComplete(result);
        }
      }
    } catch (error) {
      if (signal.aborted) return;
      if (!error.status || error.status >= 500 || (error.status === 409 && error.detail === 'stale')) {
        // A lost reply can follow a committed transition. Queued taps need a fresh generation.
        state.active = null;
        setActive(null);
        if (await refresh(state).catch(() => null) && stillEligible()) current.current.onStale();
      }
      if (stillEligible() && error.detail !== 'stale' && error.status !== 429 && error.status !== 404 &&
                 !(error.status === 409 && ['busy', busyDetail].includes(error.detail))) {
        current.current.onError(error.message);
      }
    }
  }, [refresh]);

  const activate = useCallback(async (scene, manual = false) => {
    const state = session.current;
    state.deferred = null;
    const intent = ++state.intent;
    const selectedRevision = current.current.revision;
    if (state.flight) await state.flight;
    if (state.controller.signal.aborted || intent !== state.intent) return;
    if (current.current.revision !== selectedRevision) {
      current.current.onStale();
      return;
    }
    const flight = transition(scene, intent, manual);
    state.flight = flight;
    try {
      await flight;
    } finally {
      if (state.flight === flight) state.flight = null;
    }
  }, [transition]);

  const reconnect = useCallback(async () => {
    const state = session.current;
    if (!state) return;
    if (state.flight) await state.flight;
    if (!await refresh(state)) return;
    const tap = state.deferred;
    if (tap && tap.intent === state.intent && tap.revision === current.current.revision && current.current.enabled) {
      await activate(tap.scene, true);
    }
  }, [activate, refresh]);

  const confirmed = active?.target === target && active.revision === revision;
  const failed = !confirmed && failedRead?.target === target && failedRead.revision === revision;
  return { activeScene: confirmed ? active.scene : null, generation: confirmed ? active.generation : null, ready: confirmed, failed, activate, reconnect };
}
