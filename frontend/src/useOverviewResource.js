import { useCallback, useEffect, useState } from 'react';
import { request } from './api.js';

export default function useOverviewResource(path, interval, enabled = true, foregroundThrottle = 0) {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [version, refresh] = useState(0);
  useEffect(() => {
    if (!enabled) return undefined;
    const controller = new AbortController();
    let pending = false;
    let lastAttempt = -Infinity;
    async function load() {
      if (pending || document.hidden) return;
      pending = true;
      lastAttempt = performance.now();
      try {
        const result = await request(path, { signal: controller.signal });
        if (!controller.signal.aborted) { setData(result); setError(''); }
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
      } finally {
        pending = false;
      }
    }
    load();
    const timer = window.setInterval(load, interval);
    function onForeground() {
      if (performance.now() - lastAttempt >= foregroundThrottle) load();
    }
    document.addEventListener('visibilitychange', onForeground);
    if (foregroundThrottle) window.addEventListener('focus', onForeground);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onForeground);
      if (foregroundThrottle) window.removeEventListener('focus', onForeground);
    };
  }, [path, interval, version, enabled, foregroundThrottle]);

  const replace = useCallback((value) => {
    setData(value);
    setError('');
    refresh((current) => current + 1);
  }, []);
  const retry = useCallback(() => refresh((value) => value + 1), []);
  return { data, setData, error, replace, retry };
}
