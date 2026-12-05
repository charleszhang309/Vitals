import { useEffect, useRef, useState } from 'react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';

const path = '/api/focus/timer';
const legacyKey = 'vitals-focus-timer';
const cacheKey = 'vitals-focus-snapshot';
const choiceKey = 'vitals-focus-idle-minutes';
const migrationBackoffMs = 1000;
const empty = { state: 'idle', duration_s: 1800, remaining_s: 1800, revision: 0, label: null };
export const presets = [15, 30, 45];
export const validFocusMinutes = (minutes) => Number.isInteger(minutes) && minutes >= 1 && minutes <= 180;

function read(key) {
  try { return JSON.parse(localStorage.getItem(key)); } catch { return null; }
}

function clearLegacy(id) {
  try {
    if (read(legacyKey)?.id === id) localStorage.removeItem(legacyKey);
  } catch { /* Storage may be unavailable. */ }
}

function valid(value) {
  return ['idle', 'paused', 'running'].includes(value?.state) && Number.isInteger(value.revision)
    && Number.isFinite(value.remaining_s) && Number.isFinite(value.duration_s);
}

function legacyPayload(saved) {
  if (!validFocusMinutes(saved?.minutes) || !Number.isFinite(saved.deadline)
      || !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(saved.id)) return null;
  const duration = saved.minutes * 60;
  const start = new Date(saved.started ?? (saved.deadline - duration * 1000));
  const end = new Date(saved.deadline);
  if (!Number.isFinite(start.getTime()) || !Number.isFinite(end.getTime())) return null;
  return { session_id: saved.id, started_at: start.toISOString(), deadline: end.toISOString(),
    duration_s: duration, label: saved.label ?? null };
}

function restore() {
  const cached = read(cacheKey);
  if (valid(cached) && (cached.state !== 'running' || Number.isFinite(cached.deadline))) return cached;
  const saved = legacyPayload(read(legacyKey));
  return saved ? { ...empty, ...saved, state: 'running', deadline: Date.parse(saved.deadline) } : empty;
}

export function focusClock(milliseconds) {
  const seconds = Math.max(0, Math.ceil(milliseconds / 1000));
  return `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}`;
}

function localSnapshot(value) {
  return { ...value, deadline: value.state === 'running' ? Date.now() + value.remaining_s * 1000 : null };
}

function preview(current, action, seconds, label) {
  if (action === 'start') return localSnapshot({ ...current, state: 'running', duration_s: seconds, remaining_s: seconds, label });
  if (action === 'resume') return localSnapshot({ ...current, state: 'running' });
  if (action === 'pause') return localSnapshot({ ...current, state: 'paused', remaining_s: Math.max(0, current.deadline - Date.now()) / 1000 });
  if (action === 'extend') return { ...current, duration_s: current.duration_s + seconds,
    remaining_s: current.remaining_s + seconds, deadline: current.deadline && current.deadline + seconds * 1000 };
  return localSnapshot({ ...current, state: 'idle', label: null, remaining_s: current.duration_s });
}

export function useFocusTimer(connection) {
  const [timer, setTimer] = useState(restore);
  const [ready, setReady] = useState(false);
  const [busy, setBusy] = useState(false);
  const [now, setNow] = useState(Date.now);
  const [choice, setChoice] = useState(() => {
    const saved = read(choiceKey);
    return validFocusMinutes(saved) ? saved : null;
  });
  const [notice, setNotice] = useState('');
  const [completion, setCompletion] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [migrationPending, setMigrationPending] = useState(false);
  const session = useRef(null);
  const synced = connection === 'online' && ready;

  useEffect(() => {
    setReady(false);
    setBusy(false);
    if (connection !== 'online') return undefined;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const channel = { current: null, confirmed: null, ready: false, pending: false };
    session.current = channel;
    let pendingLegacy = null;
    let migrating = false;
    let attemptedRevision = -1;
    let retryAfter = null;
    let idleRetry;

    function markReady() {
      channel.ready = true;
      setReady(true);
    }

    function retryWhenIdle() {
      if (!pendingLegacy || migrating || channel.current.state !== 'idle') return;
      if (channel.current.revision > attemptedRevision) {
        void migrate();
      } else if (retryAfter !== null) {
        // Coalesce idle pushes during backoff. A failure alone never arms a timer.
        const delay = retryAfter - Date.now();
        if (delay <= 0) void migrate();
        else if (idleRetry === undefined) idleRetry = setTimeout(() => {
          idleRetry = undefined;
          retryWhenIdle();
        }, delay);
      }
    }

    function accept(value) {
      if (controller.signal.aborted || !valid(value)) return;
      if (channel.current && value.revision < channel.current.revision) return;
      channel.confirmed = value;
      if (channel.current?.revision !== value.revision) {
        if (channel.current && value.state === 'idle' && value.updated_by === 'timer') {
          setNotice(t('专注完成，已计入今日统计。'));
          setCompletion(value.revision);
        }
        if (value.state !== 'idle') {
          setChoice(null);
          try { localStorage.removeItem(choiceKey); } catch { /* Memory still works. */ }
        }
        channel.current = localSnapshot(value);
        try { localStorage.setItem(cacheKey, JSON.stringify(channel.current)); } catch { /* Memory still works. */ }
      }
      setTimer(channel.current);
      setNow(Date.now());
      retryWhenIdle();
    }
    channel.accept = accept;
    channel.options = options;
    function pushed(event) { accept(event.detail); }

    async function migrate() {
      if (migrating || !pendingLegacy) return;
      const legacy = pendingLegacy;
      migrating = true;
      clearTimeout(idleRetry);
      idleRetry = undefined;
      retryAfter = null;
      attemptedRevision = channel.current.revision;
      try {
        const imported = await sendJson('PUT', path + '/migration', { ...legacy, revision: attemptedRevision }, options);
        if (controller.signal.aborted) return;
        if (!valid(imported)) {
          retryAfter = Date.now() + migrationBackoffMs;
          return;
        }
        acknowledgeLegacy();
        accept(imported);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error.status !== 409) retryAfter = Date.now() + migrationBackoffMs;
        if (!valid(error.detail)) return;
        const { imported_session_id, ...winner } = error.detail;
        accept(winner);
        if (error.status !== 409) return;
        if (imported_session_id === legacy.session_id.toLowerCase()) acknowledgeLegacy();
      } finally {
        migrating = false;
        // A newer idle frame may have arrived while the PUT was in flight.
        if (!controller.signal.aborted && channel.current.revision > attemptedRevision) retryWhenIdle();
      }
      markReady();
    }
    function acknowledgeLegacy() {
      clearLegacy(pendingLegacy.session_id);
      pendingLegacy = null;
      setMigrationPending(false);
    }
    channel.retryMigration = migrate;

    let loading = false;
    let initialized = false;
    let advertisedRevision = -1;
    function revisionChanged(event) {
      advertisedRevision = event.detail;
      if (advertisedRevision > (channel.confirmed?.revision ?? -1)) void load();
    }
    async function load() {
      if (loading) return;
      loading = true;
      const revisionAtStart = advertisedRevision;
      try {
        const value = await request(path, options);
        if (controller.signal.aborted || !valid(value)) return;
        accept(value);
        if (!initialized) {
          initialized = true;
          pendingLegacy = legacyPayload(read(legacyKey));
          setMigrationPending(Boolean(pendingLegacy));
          if (pendingLegacy) {
            await migrate();
            return;
          }
        }
        markReady();
      } catch {
        if (!controller.signal.aborted) {
          channel.ready = false;
          setReady(false);
        }
      } finally {
        loading = false;
        // A frame may announce a change after this GET took its snapshot.
        if (!controller.signal.aborted && advertisedRevision > revisionAtStart
            && advertisedRevision > (channel.confirmed?.revision ?? -1)) void load();
      }
    }
    window.addEventListener('vitals-focus-timer', pushed);
    window.addEventListener('vitals-focus-reconcile', load);
    window.addEventListener('vitals-focus-revision', revisionChanged);
    void load();
    return () => {
      controller.abort();
      clearTimeout(idleRetry);
      session.current = null;
      if (channel.current) setTimer(channel.current);
      window.removeEventListener('vitals-focus-timer', pushed);
      window.removeEventListener('vitals-focus-reconcile', load);
      window.removeEventListener('vitals-focus-revision', revisionChanged);
    };
  }, [connection, attempt]);

  useEffect(() => {
    if (!timer.deadline) return undefined;
    let timeout;
    function tick() {
      clearTimeout(timeout);
      if (document.hidden) return;
      const current = Date.now();
      setNow(current);
      const left = timer.deadline - current;
      if (left > 0) timeout = setTimeout(tick, left % 1000 || 1000);
    }
    tick();
    document.addEventListener('visibilitychange', tick);
    return () => { clearTimeout(timeout); document.removeEventListener('visibilitychange', tick); };
  }, [timer.deadline]);

  async function change(channel, action, seconds, label) {
    channel.pending = true;
    setBusy(true);
    setNotice('');
    const current = channel.current;
    setNow(Date.now());
    setTimer(preview(current, action, seconds, label));
    try {
      const value = await sendJson('PUT', path, { action, revision: current.revision, duration_s: seconds, label }, channel.options);
      if (session.current !== channel || !valid(value)) throw new Error(t('暂不可用'));
      channel.accept(value);
      return channel.confirmed;
    } catch (error) {
      if (session.current === channel) {
        if ((error.status === 409 || error.status === 422) && valid(error.detail)) channel.accept(error.detail);
        else {
          channel.ready = false;
          setTimer(channel.current);
          setReady(false);
        }
      }
      throw error;
    } finally {
      channel.pending = false;
      if (session.current === channel) setBusy(false);
    }
  }

  const minutes = timer.state === 'idle' && choice !== null ? choice : timer.duration_s / 60;
  const remaining = timer.state === 'idle' ? minutes * 60000
    : timer.state === 'running' ? Math.max(0, timer.deadline - now) : timer.remaining_s * 1000;
  const finishing = timer.state === 'running' && remaining === 0;
  async function mutate(channel, action, duration, label) {
    if (!channel?.ready || channel.pending) throw new Error(t('暂不可用'));
    const current = channel.confirmed;
    const selected = duration ?? ((current.state === 'idle' ? choice : null) ?? current.duration_s / 60);
    const seconds = Math.round(selected * 60);
    if (action === 'reset' && Number.isFinite(selected)) {
      setChoice(selected);
      try { localStorage.setItem(choiceKey, JSON.stringify(selected)); } catch { /* Memory still works. */ }
      setNotice('');
      if (current.state === 'idle') return current;
      return change(channel, 'stop');
    }
    if (action === 'extend' && current.state !== 'idle') return change(channel, 'extend', seconds);
    if (current.state === 'running' && (action === 'toggle' || action === 'pause')) return change(channel, 'pause');
    if ((action === 'toggle' || action === 'start') && current.state !== 'running') {
      if (current.state === 'paused' && (action === 'toggle' || seconds === current.duration_s)) return change(channel, 'resume');
      if (seconds >= 1 && seconds <= 10800) return change(channel, 'start', seconds, label);
    }
    throw new Error(t('暂不可用'));
  }
  function control(action, duration, label) {
    const channel = session.current;
    const promise = mutate(channel, action, duration, label);
    // Button handlers can ignore the promise. Deck callers await the original rejection.
    promise.catch(error => { if (channel && session.current === channel) setNotice(error.message); });
    return promise;
  }
  return { minutes, remaining, finishing, label: timer.label, running: timer.state === 'running' && !finishing,
    paused: timer.state === 'paused', notice, completion, available: synced, unsynced: !synced, busy,
    migrationPending, retryMigration: () => session.current?.retryMigration(),
    retry: () => setAttempt(n => n + 1), reset: next => control('reset', next), control, toggle: () => control('toggle') };
}
