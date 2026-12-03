import { useCallback, useEffect, useMemo, useState } from 'react';
import { httpUrl, request } from './api.js';

const staleLimit = 30_000;

export function useMedia(enabled) {
  const [{ reading, failed }, setMedia] = useState({ reading: null, failed: false });
  const [selectedId, select] = useState(null);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    if (!enabled) return undefined;
    const controller = new AbortController();
    let pending = false;
    async function load() {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const state = await request('/api/media/state', { signal: controller.signal });
        if (['desktop_unavailable', 'media_unavailable'].includes(state?.reason)) throw new Error(state.reason);
        if (!controller.signal.aborted) setMedia({ reading: { state, received: performance.now() }, failed: false });
      } catch {
        if (!controller.signal.aborted) {
          const now = performance.now();
          setMedia((previous) => ({ failed: true,
            reading: now - previous.reading?.received < staleLimit ? previous.reading : null }));
        }
      } finally {
        pending = false;
      }
    }
    load();
    const timer = window.setInterval(load, 1800);
    document.addEventListener('visibilitychange', load);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', load);
    };
  }, [enabled, revision]);

  useEffect(() => {
    if (!failed || !reading) return undefined;
    const remaining = staleLimit - (performance.now() - reading.received);
    const timeout = window.setTimeout(() => {
      setMedia((previous) => previous.failed && previous.reading === reading ? { reading: null, failed: true } : previous);
    }, remaining);
    return () => window.clearTimeout(timeout);
  }, [failed, reading]);

  const reload = useCallback(() => setRevision((value) => value + 1), []);
  return useMemo(() => {
    const state = reading?.state;
    const sessions = state?.sessions ?? [];
    const current = sessions.find((item) => item.session_id === state?.current_session_id) ?? null;
    const track = sessions.find((item) => item.session_id === selectedId) ?? current;
    return { sessions, track, current, reason: state?.reason, received: reading?.received ?? 0,
      stale: failed && Boolean(reading), unavailable: failed && !reading, select, reload };
  }, [reading, failed, selectedId, reload]);
}

export function artworkUrl(track) {
  if (track.agent_id) {
    const query = new URLSearchParams({ version: track.artwork_version });
    return httpUrl('/api/agents/' + encodeURIComponent(track.agent_id) + '/artwork?' + query).href;
  }
  const query = new URLSearchParams({ session_id: track.session_id, version: track.artwork_version });
  return httpUrl(`/api/media/artwork?${query}`).href;
}
