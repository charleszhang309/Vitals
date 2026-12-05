import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import DeckPage from '../src/DeckPage.jsx';
import { setLocale } from '../src/i18n/messages.js';

function mountDeck(firstStep, focus = { available: true }) {
  setLocale('en-US');
  vi.stubGlobal('EventSource', class { close() {} });
  vi.stubGlobal('localStorage', { getItem: () => null, setItem: vi.fn() });
  const steps = ['media', 'focus'].map(id => ({ action: { id, params: {} }, delay_ms: 0 }));
  const tile = { kind: 'action', title: 'Macro', steps };
  const scene = { id: 'work', title: 'Work', grid: '3x2', tiles: [tile] };
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    switch (url.pathname) {
      case '/api/deck': return Response.json({ revision: 1, device: 'hub', layout: { scenes: [scene] } });
      case '/api/deck/scene/active': return Response.json({ target: 'hub', revision: 1, scene: 'work', generation: 'scene' });
      case '/api/deck/catalog': return Response.json({ actions: [], launchers: [], plugins: [] });
      case '/api/deck/run':
      case '/api/deck/run/cancel': {
        const body = JSON.parse(options.body);
        calls.push([url.pathname, body]);
        if (body.step === 0) return firstStep();
        if (url.pathname.endsWith('/cancel')) return new Response(null, { status: 204 });
        return Response.json({ generation: body.generation, results: [] });
      }
      default: return Response.json({});
    }
  }));
  const page = timer => <DeckPage defaultDevice="hub" hub={{ device_id: 'hub', name: 'Hub' }} devices={[]} focus={timer}
    refreshDevices={() => {}} close={() => {}} />;
  const view = render(page(focus));
  return { calls, setFocus: timer => view.rerender(page(timer)) };
}

it('shows the existing busy feedback and sends no continuation or cancellation', async () => {
  const { calls } = mountDeck(() => Response.json({ detail: 'busy' }, { status: 409 }));
  fireEvent.click(await screen.findByRole('button', { name: 'Macro' }));
  expect((await screen.findByRole('alert')).textContent).toBe('This device is already running a Deck action.');
  expect(calls).toHaveLength(1);
});

it('releases the reservation when a per-step eligibility check stops the run', async () => {
  let finish;
  const first = new Promise(resolve => { finish = resolve; });
  const { calls, setFocus } = mountDeck(() => first);
  fireEvent.click(await screen.findByRole('button', { name: 'Macro' }));
  await waitFor(() => expect(calls).toHaveLength(1));
  setFocus({ available: false });
  await act(async () => finish(Response.json({ generation: 'run-grant', results: [] })));
  expect((await screen.findByRole('alert')).textContent).toBe('Not synced');
  expect(calls).toEqual([
    ['/api/deck/run', { target: 'hub', revision: 1, scene: 'work', slot: 0, step: 0, generation: 'scene' }],
    ['/api/deck/run/cancel', { target: 'hub', generation: 'run-grant' }],
  ]);
});

it('echoes the run generation and needs no cleanup request after the final step', async () => {
  const { calls } = mountDeck(() => Response.json({ generation: 'run-grant', results: [] }));
  fireEvent.click(await screen.findByRole('button', { name: 'Macro' }));
  await screen.findByText('Action complete');
  expect(calls.map(([path, body]) => [path, body.step, body.generation])).toEqual([
    ['/api/deck/run', 0, 'scene'], ['/api/deck/run', 1, 'run-grant'],
  ]);
});
