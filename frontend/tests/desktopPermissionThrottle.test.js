import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

test('rapid focus changes refresh each desktop permission at most once per five seconds', async () => {
  const source = readFileSync(new URL('../../desktop/startup/settings.js', import.meta.url), 'utf8');
  const newElement = () => ({
    dataset: {},
    addEventListener() {},
    classList: { toggle() {} },
  });
  const elements = new Map();
  const form = { ...newElement(), elements: { role: {} }, querySelector: newElement };
  const timers = [];
  const calls = [];
  const focusListeners = [];
  const focus = () => focusListeners.forEach((listener) => listener());
  let now = 0;
  let inFlight = 0;
  let maxInFlight = 0;
  let complete;

  runInNewContext(source, {
    document: {
      documentElement: {},
      querySelector: () => form,
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, newElement());
        return elements.get(id);
      },
    },
    location: { search: '', hash: '' },
    URL, URLSearchParams,
    performance: { now: () => now },
    setTimeout: (callback, delay) => timers.push({ callback, due: now + delay }),
    window: {
      addEventListener(event, callback) {
        assert.equal(event, 'focus');
        focusListeners.push(callback);
      },
      __TAURI__: { core: {
        async invoke(command) {
          if (command === 'read_desktop_settings') return { role: 'hub', url: '' };
          calls.push([command, now]);
          maxInFlight = Math.max(maxInFlight, ++inFlight);
          return new Promise((resolve) => {
            complete = () => {
              inFlight--;
              resolve({ allowed: true, enabled: false, post_event: true });
            };
          });
        },
      } },
    },
  });

  const flush = () => new Promise((resolve) => setImmediate(resolve));
  async function advance(time) {
    now = time;
    for (const timer of timers.splice(0)) {
      if (timer.due <= now) timer.callback();
      else timers.push(timer);
    }
    await flush();
  }

  await advance(0);
  for (let i = 0; i < 10; i++) focus();
  assert.deepEqual(calls, [['keyboard_control_status', 0]]);
  complete();
  await flush();
  assert.deepEqual(calls[1], ['screen_capture_status', 0]);
  complete();
  await flush();
  for (let i = 0; i < 10; i++) focus();
  await advance(4999);
  assert.equal(calls.length, 2);
  await advance(5000);
  assert.deepEqual(calls[2], ['keyboard_control_status', 5000]);
  assert.equal(calls.length, 3);
  complete();
  await flush();
  assert.deepEqual(calls[3], ['screen_capture_status', 5000]);
  complete();
  await flush();
  assert.equal(maxInFlight, 1);
});
