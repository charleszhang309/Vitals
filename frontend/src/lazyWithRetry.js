import { lazy } from 'react';

const reloadKey = 'vitals.chunk-reload-at';

export function reloadOnce() {
  const now = Date.now();
  try {
    const stored = window.sessionStorage.getItem(reloadKey);
    if (stored !== null && now - Number(stored) < 30_000) return false;
    window.sessionStorage.setItem(reloadKey, String(now));
  } catch {
    // Without a persistent timestamp the next document could reload forever.
    return false;
  }
  window.location.reload();
  return true;
}

export function isChunkLoadError(error) {
  const message = typeof error === 'string' ? error : error?.message;
  return error?.name === 'ChunkLoadError' ||
    (typeof message === 'string' &&
      /failed to fetch dynamically imported module|importing a module script failed|error loading dynamically imported module/i.test(message));
}

export function lazyWithRetry(factory, name) {
  async function load() {
    const module = await factory();
    // A cancelled vite:preloadError makes Vite resolve a failed import to undefined.
    if (module?.default == null) throw new Error(`Missing default export for ${name}`);
    return module;
  }

  return lazy(async () => {
    try {
      return await load();
    } catch {
      await new Promise((resolve) => setTimeout(resolve, 400));
    }
    try {
      return await load();
    } catch (cause) {
      const error = new Error(`Could not load ${name}`, { cause });
      error.name = 'ChunkLoadError';
      throw error;
    }
  });
}
