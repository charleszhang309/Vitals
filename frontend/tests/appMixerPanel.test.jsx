import { render, screen, waitFor } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import AppMixer from '../src/AppMixer.jsx';
import { setLocale } from '../src/i18n/messages.js';

const replies = vi.hoisted(() => ({ sessions: [] }));
vi.mock('../src/api.js', () => ({
  request: () => Promise.resolve({ sessions: replies.sessions }),
  sendJson: () => new Promise(() => {}),
}));

it('hides the Control page card until an app has an audio session', async () => {
  setLocale('en-US');
  replies.sessions = [];
  const empty = render(<AppMixer target="hub" panel />);
  await waitFor(() => expect(empty.container.innerHTML).toBe(''));
  empty.unmount();
  replies.sessions = [{ app: 'spotify.exe', name: 'Spotify', percent: 40, muted: false, active: true }];
  render(<AppMixer target="hub" panel />);
  expect(await screen.findByRole('heading', { name: 'App Volume' })).toBeTruthy();
  expect(screen.getByText('Spotify')).toBeTruthy();
});
