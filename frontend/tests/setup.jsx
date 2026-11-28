import { cleanup } from '@testing-library/react';
import { afterEach, vi } from 'vitest';

window.matchMedia ??= (media) => ({
  media, matches: false,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
