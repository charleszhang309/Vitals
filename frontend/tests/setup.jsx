import { cleanup } from '@testing-library/react';
import { afterEach, beforeEach, vi } from 'vitest';

// Vitest aliases window to globalThis. Prefer the backing jsdom realm even
// when Node already defines zero-configuration Web Storage accessors.
for (const key of ['localStorage', 'sessionStorage']) {
  Object.defineProperty(globalThis, key, { configurable: true, get: () => jsdom.window[key] });
}
beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});

window.matchMedia ??= (media) => ({
  media, matches: false,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
