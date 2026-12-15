import { useEffect, useState } from 'react';

function localMidnight(now) {
  const date = new Date(now);
  date.setHours(0, 0, 0, 0);
  return date;
}

export function useLocalDate() {
  return useClock();
}

export function useClock(period) {
  const [now, setNow] = useState(() => period ? Date.now() : +localMidnight(Date.now()));
  useEffect(() => {
    let timer;
    function sync() {
      window.clearTimeout(timer);
      if (document.hidden) return;
      const current = Date.now();
      if (period) {
        setNow(current);
        timer = window.setTimeout(sync, period - current % period);
      } else {
        const midnight = localMidnight(current);
        setNow(midnight.getTime());
        midnight.setDate(midnight.getDate() + 1);
        timer = window.setTimeout(sync, midnight.getTime() - current);
      }
    }
    sync();
    document.addEventListener('visibilitychange', sync);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', sync);
    };
  }, [period]);
  return now;
}
