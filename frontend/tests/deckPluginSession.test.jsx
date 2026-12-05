import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import DeckPlugins from '../src/DeckPlugins.jsx';
import { setLocale } from '../src/i18n/messages.js';

it.each([false, true])('uses the inventory host session for plugin management (can_manage=%s)', async canManage => {
  setLocale('en-US');
  const inventory = { can_manage: canManage, installed: [], catalog: [{ id: 'demo', version: '1' }] };
  const changed = vi.fn();
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(inventory)));
  render(<DeckPlugins close={() => {}} onChange={changed} />);
  await screen.findByText('demo');
  expect(screen.queryByText(/management key|unlock/i)).toBeNull();
  expect(screen.queryByText('Manage Deck plugins on the Vitals host.') !== null).toBe(!canManage);
  const install = screen.queryByRole('button', { name: 'Install' });
  if (canManage) {
    fireEvent.click(install);
    await waitFor(() => expect(changed).toHaveBeenCalledOnce());
  } else expect(install).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url.pathname)).toEqual(canManage
    ? ['/api/deck/plugins', '/api/deck/plugins/install'] : ['/api/deck/plugins']);
  expect(fetch.mock.calls.every(([, init]) => !init.headers.has('X-Vitals-Deck-Key'))).toBe(true);
});
