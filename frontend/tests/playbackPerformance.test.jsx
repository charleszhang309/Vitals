import { act, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import AmllLyrics from '../src/AmllLyrics.jsx';
import DeckPage from '../src/DeckPage.jsx';
import { request } from '../src/api.js';

const probes = vi.hoisted(() => ({ rendered: vi.fn(), setCurrentTime: vi.fn() }));
vi.mock('@applemusic-like-lyrics/react', async () => {
  const { forwardRef, useImperativeHandle } = await import('react');
  return { LyricPlayer: forwardRef((props, ref) => {
    probes.rendered();
    useImperativeHandle(ref, () => ({ lyricPlayer: { setCurrentTime: probes.setCurrentTime } }), []);
    return null;
  }) };
});
vi.mock('../src/api.js', async (load) => ({ ...(await load()), request: vi.fn() }));

it('advances all 60 frame timestamps without rendering the lyrics component tree again', () => {
  let frame;
  vi.stubGlobal('requestAnimationFrame', (cb) => { frame = cb; return 1; });
  vi.stubGlobal('cancelAnimationFrame', vi.fn());
  const received = performance.now();
  const { unmount } = render(<AmllLyrics lines={[]} received={received}
    track={{ position_seconds: 1, duration_seconds: 20, status: 'playing' }} />);
  const initial = probes.rendered.mock.calls.length;
  for (let n = 1; n <= 60; n++) act(() => frame(received + n * 1000 / 60));
  expect(probes.rendered.mock.calls.length - initial).toBe(0);
  expect(probes.setCurrentTime).toHaveBeenLastCalledWith(2000);
  unmount();
  expect(cancelAnimationFrame).toHaveBeenCalled();
});

it('coalesces Deck opening with the initial SSE revision and fetches newer revisions', async () => {
  let source;
  vi.stubGlobal('EventSource', class { constructor() { source = this; } close() {} });
  const reads = [];
  request.mockImplementation((url) => url.startsWith('/api/deck?') ?
    new Promise((resolve) => reads.push(resolve)) : Promise.resolve({}));
  await act(async () => {
    render(<DeckPage hub={{ device_id: 'hub', name: 'Hub', platform: 'windows', online: true }}
      devices={[]} focus={{}} defaultDevice="hub" />);
  });
  expect(screen.getByRole('heading', { name: 'Vitals Deck' })).toBeTruthy();
  const profile = (revision) => ({ revision, device: 'hub', source: 'hub', layout: { scenes: [] } });
  act(() => source.onmessage({ data: '5' }));
  expect(reads).toHaveLength(1);
  await act(async () => reads[0](profile(3)));
  expect(reads).toHaveLength(2);
  await act(async () => reads[1](profile(5)));
  act(() => source.onmessage({ data: '5' }));
  expect(reads).toHaveLength(2);
});
