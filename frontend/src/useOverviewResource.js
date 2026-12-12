import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { request } from './api.js';

/**
 * Polls `path` while enabled and the page is visible. Optional `headers` ride on every poll;
 * a change to them triggers an immediate reload so the hub learns about it without waiting a full interval.
 * A null interval loads once, and `read` requests a single refresh even when polling is disabled.
 */
export default function useOverviewResource(path, interval, enabled = true, foregroundThrottle = 0, headers = undefined, lastRead) {
  const headerKey = headers ? JSON.stringify(headers) : '';
  const latestHeaders = useRef(headers);
  latestHeaders.current = headers;
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [version, refresh] = useState(0);
  const loader = useRef(null);
  const activeRequest = useRef(null);
  const read = useCallback(() => loader.current?.(), []);
  useEffect(() => {
    const controller = new AbortController();
    activeRequest.current = controller;
    let pending = false;
    let lastAttempt = -Infinity;
    const polls = enabled && interval != null;
    function resumeRead() {
      if (document.hidden) return;
      document.removeEventListener('visibilitychange', resumeRead);
      void load();
    }
    async function load() {
      if (document.hidden) {
        if (!polls) document.addEventListener('visibilitychange', resumeRead);
        return;
      }
      if (pending) return;
      pending = true;
      lastAttempt = performance.now();
      try {
        const result = await request(path, { signal: controller.signal, headers: latestHeaders.current });
        if (!controller.signal.aborted) {
          if (lastRead) lastRead.current = { data: result, startedAt: lastAttempt };
          setData(result);
          setError('');
        }
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
      } finally {
        pending = false;
      }
    }
    loader.current = load;
    if (enabled) void load();
    const timer = polls ? window.setInterval(load, interval) : null;
    function onForeground() {
      if (performance.now() - lastAttempt >= foregroundThrottle) load();
    }
    if (polls) {
      document.addEventListener('visibilitychange', onForeground);
      if (foregroundThrottle) window.addEventListener('focus', onForeground);
    }
    return () => {
      loader.current = null;
      controller.abort();
      document.removeEventListener('visibilitychange', resumeRead);
      if (polls) {
        window.clearInterval(timer);
        document.removeEventListener('visibilitychange', onForeground);
        if (foregroundThrottle) window.removeEventListener('focus', onForeground);
      }
    };
  }, [path, interval, version, enabled, foregroundThrottle, headerKey, lastRead]);

  const replace = useCallback((value) => {
    activeRequest.current?.abort(); // A response from before replacement must not restore the old state.
    setData(value);
    setError('');
    refresh((current) => current + 1);
  }, []);
  const retry = useCallback(() => refresh((value) => value + 1), []);
  return useMemo(() => ({ data, setData, error, replace, retry, read }), [data, error, replace, retry, read]);
}
