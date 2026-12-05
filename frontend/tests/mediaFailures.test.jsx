import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import ControlPage from '../src/ControlPage.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';
import { useMedia } from '../src/useMedia.js';

const track = { title: 'A track', status: 'paused', session_id: 'player' };
const playing = { sessions: [track], current_session_id: 'player' };
const hub = { device_id: 'hub', name: 'Hub', platform: 'linux', online: true };

function Control() {
  const media = useMedia(true);
  return <><output data-testid="media-state">{media.stale ? 'stale' : media.unavailable ? 'unavailable' : 'ready'}</output>
    <ControlPage media={media} hub={hub} devices={[]} power={{}} open={false} /></>;
}

afterEach(() => vi.useRealTimers());

it.each([null, 'desktop_unavailable', 'media_unavailable'])('keeps a stale track on a %s failure, then retries and recovers', async (reason) => {
  vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout', 'setInterval', 'clearInterval'] });
  const media = vi.fn().mockResolvedValue(reason ? { sessions: [], reason } : null).mockResolvedValueOnce(playing);
  vi.stubGlobal('fetch', vi.fn(async (url) => {
    if (url.pathname !== '/api/media/state') return Response.json({});
    const result = await media();
    return result ? Response.json(result) : Response.json({}, { status: 503 });
  }));
  await act(async () => { render(<I18nProvider><Control /></I18nProvider>); });
  // fix2-ui R3 remounts the card when the issuing session changes or disappears.
  const player = () => within(screen.getByRole('region', { name: 'Now playing' }));
  expect(player().getByText('A track')).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(1799));
  expect(media).toHaveBeenCalledTimes(1);
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(media).toHaveBeenCalledTimes(2);
  expect(screen.getByTestId('media-state').textContent).toBe('stale');
  await act(() => vi.advanceTimersByTimeAsync(28_199));
  expect(player().getByText('A track')).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(player().getByText('Media information is temporarily unavailable')).toBeTruthy();
  expect(player().queryByText('Nothing is playing')).toBeNull();

  media.mockResolvedValueOnce({ sessions: [] });
  await act(async () => { fireEvent.click(player().getByRole('button', { name: 'Retry' })); });
  expect(player().getByText('Nothing is playing')).toBeTruthy();
  expect(player().queryByRole('button', { name: 'Retry' })).toBeNull();
  expect(screen.getByTestId('media-state').textContent).toBe('ready');
});
