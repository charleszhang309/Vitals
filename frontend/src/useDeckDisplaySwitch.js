import { useCallback, useSyncExternalStore } from 'react';

export const zenKey = 'vitals.deck.zen';
export const pauseKey = device => `vitals.deck.pauseAutoSwitch.${device}`;
const localChange = 'vitals:deck-display';
const temporary = new Map();

export function useDeckDisplaySwitch(key) {
  const subscribe = useCallback(notify => {
    function changed(event) {
      if (event.type === 'storage') {
        if (event.key !== null && event.key !== key) return;
        temporary.delete(key);
      } else if (event.detail !== key) return;
      notify();
    }
    window.addEventListener('storage', changed);
    window.addEventListener(localChange, changed);
    return () => {
      window.removeEventListener('storage', changed);
      window.removeEventListener(localChange, changed);
    };
  }, [key]);
  const checked = useSyncExternalStore(subscribe, () => {
    if (temporary.has(key)) return temporary.get(key);
    try { return localStorage.getItem(key) === '1'; } catch { return false; }
  });
  function change(value, allowTemporary = false) {
    let saved = true;
    try {
      localStorage.setItem(key, value ? '1' : '0');
      temporary.delete(key);
    } catch {
      if (!allowTemporary) return false;
      saved = false;
      temporary.set(key, value);
    }
    window.dispatchEvent(new CustomEvent(localChange, { detail: key }));
    return saved;
  }
  return [checked, change];
}
