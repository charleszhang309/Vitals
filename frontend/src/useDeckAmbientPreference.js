import { useState } from 'react';

const preference = 'vitals.deck.ambientMinutes';

export default function useDeckAmbientPreference() {
  const [minutes, setMinutes] = useState(() => {
    try {
      const value = Number(localStorage.getItem(preference));
      return [2, 5, 10].includes(value) ? value : 0;
    } catch { return 0; }
  });
  return [minutes, (value) => {
    setMinutes(value);
    try { localStorage.setItem(preference, String(value)); } catch { /* storage unavailable */ }
  }];
}
