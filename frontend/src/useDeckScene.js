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

  const refresh = useCallback(async (state = session.current) => {
    if (!state || state.revision == null || state.controller.signal.aborted) return null;
    const { signal } = state.controller;
    const read = ++state.read;
    const { revision, version } = state;
    const target = state.target;
    if (!state.active) setFailedRead(null);
    const value = await request(`${root}/active?target=${encodeURIComponent(target)}`, { signal, timeoutMs: 4000 })
      .catch(() => null);
    if (signal.aborted || read !== state.read || version !== state.version) return null;
    if (value?.revision !== revision || value.target !== target ||
        typeof value.generation !== 'string' || !value.generation ||
        (value.scene !== null && !current.current.scenes?.some((scene) => scene.id === value.scene))) {
      if (!state.active) setFailedRead({ target, revision });
      return null;
    }
    state.active = value;
    setActive({ target: state.target, revision, scene: value.scene });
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
    state.initial = refresh(state);
  }, [target, revision, refresh]);

  const reconnect = useCallback(() => { void refresh(); }, [refresh]);

  const activate = useCallback(async (scene) => {
    const state = session.current;
    const { target, revision, enabled } = current.current;
    if (!enabled || !scene || !state || state.target !== target || state.revision !== revision) return;
    const { signal } = state.controller;
    const intent = ++state.intent;
    const sameIntent = () => !signal.aborted && state.intent === intent &&
      current.current.enabled && current.current.target === target;
    const stillEligible = () => sameIntent() && current.current.revision === revision;
    if (!state.active) {
      await state.initial;
      if (!state.active && stillEligible()) await refresh(state).catch(() => {});
      if (!state.active) return;
    }
    if (!stillEligible() || scene === state.active.scene) return;
    const expected = state.active.generation;
    const body = { target, revision, scene, expected_generation: expected };
    const send = () => sendJson('POST', `${root}/activate`, body, { signal });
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
          const value = await refresh(state).catch(() => null);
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
        setActive({ target, revision, scene: result.scene });
        if (!result.noop && state.reported !== result.generation) {
          state.reported = result.generation;
          if (current.current.enabled) await current.current.onComplete(result);
        }
      }
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 409 && error.detail === 'stale') {
        if (await refresh(state).catch(() => null) && stillEligible()) current.current.onStale();
      } else if (stillEligible() && error.status !== 429 && error.status !== 404 &&
                 !(error.status === 409 && ['busy', busyDetail].includes(error.detail))) {
        current.current.onError(error.message);
      }
    }
  }, [refresh]);

  const confirmed = active?.target === target && active.revision === revision;
  const failed = !confirmed && failedRead?.target === target && failedRead.revision === revision;
  return { activeScene: confirmed ? active.scene : null, ready: confirmed, failed, activate, reconnect };
}
