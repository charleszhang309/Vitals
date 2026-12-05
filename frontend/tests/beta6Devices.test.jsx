import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import ScratchpadPage from '../src/ScratchpadPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { setLocale } from '../src/i18n/messages.js';

it('loads named receipt-only desktops when the recipient picker opens', async () => {
  setLocale('en-US');
  const paths = [];
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    paths.push(url.pathname);
    if (url.pathname.endsWith('/recipients')) return Response.json([{ device_id: 'win', name: 'Office PC' }]);
    return Response.json([{ id: 1, kind: 'text', text: 'Delivery', created_at: '2026-12-04T12:00:00Z' }]);
  }));
  render(<I18nProvider><ScratchpadPage hub={{ device_id: 'hub', name: 'Hub' }} /></I18nProvider>);
  const choose = await screen.findByRole('button', { name: 'Send to device…' });
  expect(paths).not.toContain('/api/scratchpad/recipients');
  fireEvent.click(choose);
  const dialog = within(screen.getByRole('dialog'));
  fireEvent.click(await dialog.findByRole('button', { name: 'Office PC' }));
  expect(dialog.getByText('Send to Office PC?')).toBeTruthy();
  expect(paths.filter((path) => path.endsWith('/recipients'))).toHaveLength(1);
});
