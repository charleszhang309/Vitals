import { expect, it } from 'vitest';

it.each(['first', 'second'])('provides fresh DOM storage to the %s test', () => {
  expect(globalThis.localStorage).toBe(jsdom.window.localStorage);
  expect(window.localStorage).toBeInstanceOf(Storage);
  expect(localStorage.length).toBe(0);
  localStorage.setItem('dashboard', 'visible');
  const change = new StorageEvent('storage', { storageArea: localStorage });
  expect(change.storageArea.getItem('dashboard')).toBe('visible');
});
