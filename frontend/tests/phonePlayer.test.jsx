import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { expect, it, vi } from 'vitest';
import { request } from '../src/api.js';
import { NowPlaying } from '../src/ControlPage.jsx';
import { t } from '../src/i18n/messages.js';

vi.mock('../src/api.js', async (load) => ({ ...(await load()), request: vi.fn() }));

const phoneQuery = '(pointer: coarse) and (orientation: landscape) and (max-height: 500px)';
const track = {
  session_id: 'music', track_id: 'song', player: 'Music', title: 'Song', artist: 'Artist', album: 'Album',
  status: 'paused', position_seconds: 27, duration_seconds: 260,
  actions: { previous: true, play: true, next: true },
};
const plainLyrics = { status: 'plain', plain: 'A line from the song' };
const showLabel = t('显示歌词');
const hideLabel = t('隐藏歌词');

function renderPlayer({ matches = true, lyrics = plainLyrics, multiple = false, onAction } = {}) {
  const matchMedia = window.matchMedia;
  const query = Object.assign(new EventTarget(), { matches, media: phoneQuery });
  vi.stubGlobal('matchMedia', (value) => value === phoneQuery ? query : matchMedia(value));
  request.mockResolvedValue(lyrics);
  const onClose = vi.fn();
  const onLyrics = vi.fn();
  const select = vi.fn();
  const sessions = multiple ? [track, { session_id: 'other', player: 'Other player' }] : [track];

  function Player() {
    const [preferred, setPreferred] = useState(false);
    return <NowPlaying media={{ track, sessions, select, reload() {} }} sound={{ available: true, percent: 35 }}
      lyricsPreferred={preferred} onClose={onClose} onAction={onAction} onLyrics={(value) => {
        onLyrics(value);
        setPreferred(value);
      }} />;
  }

  render(<Player />);
  const dialog = screen.getByRole('dialog', { name: t('正在播放') });
  return {
    dialog, player: within(dialog), onClose, onLyrics, select,
    rotate(value) {
      act(() => {
        query.matches = value;
        query.dispatchEvent(new Event('change'));
      });
    },
  };
}

it('announces a transport failure in the same live region after switching to lyrics', async () => {
  let fail;
  const onAction = () => new Promise((_, reject) => { fail = reject; });
  const { dialog, player } = renderPlayer({ onAction });
  const region = dialog.querySelector('[aria-live][aria-atomic="true"]');
  expect(region).toBeTruthy();
  const toggle = dialog.querySelector('.now-lyrics-toggle');
  await waitFor(() => expect(toggle.disabled).toBe(false));
  fireEvent.click(player.getByRole('button', { name: t('播放') }));
  fireEvent.click(toggle);
  await act(async () => fail(new Error('Playback failed')));
  expect(region.textContent).toBe('Playback failed');
  expect(player.getAllByText('Playback failed')).toEqual([region]);
});

it('shows only the phone controls, elapsed and remaining time, and keeps multiple sessions reachable', async () => {
  const { dialog, player, select } = renderPlayer({ multiple: true });
  expect(dialog.querySelector('.now-footer')).toBeNull();
  expect(player.queryByText(track.album)).toBeNull();
  expect(player.getByText('0:27')).toBeTruthy();
  expect(player.getByText('-3:53')).toBeTruthy();
  expect(player.getByRole('slider', { name: t('系统主音量') })).toBeTruthy();
  expect(player.getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual([
    t('关闭播放器'), t('关闭窗口'), showLabel, showLabel, t('上一首'), t('播放'), t('下一首'), t('静音'),
  ]);
  fireEvent.change(player.getByRole('combobox', { name: t('切换播放器') }), { target: { value: 'other' } });
  expect(select).toHaveBeenCalledWith('other');
  await waitFor(() => expect(player.getAllByRole('button', { name: showLabel }).every((button) => !button.disabled)).toBe(true));
});

it('uses the icon and artwork to switch modes and removes the inactive controls from accessibility queries', async () => {
  const { dialog, player, onLyrics } = renderPlayer();
  const artwork = dialog.querySelector('.now-phone-cover');
  const toggle = dialog.querySelector('.now-lyrics-toggle');
  await waitFor(() => expect(toggle.disabled).toBe(false));
  for (const button of [artwork, toggle]) {
    expect(button.getAttribute('aria-pressed')).toBe('false');
    expect(document.getElementById(button.getAttribute('aria-controls'))).toBeTruthy();
  }

  fireEvent.click(toggle);
  expect(player.getByRole('region', { name: t('歌词') }).textContent).toBe(plainLyrics.plain);
  expect(player.queryByRole('button', { name: t('播放') })).toBeNull();
  expect(player.queryByRole('slider', { name: t('系统主音量') })).toBeNull();
  expect(player.getAllByRole('button', { name: hideLabel })).toEqual([artwork, toggle]);
  expect(artwork.getAttribute('aria-pressed')).toBe('true');
  expect(toggle.getAttribute('aria-pressed')).toBe('true');

  fireEvent.click(artwork);
  expect(player.queryByRole('region', { name: t('歌词') })).toBeNull();
  expect(player.getByRole('button', { name: t('播放') })).toBeTruthy();
  expect(player.getByRole('slider', { name: t('系统主音量') })).toBeTruthy();
  expect(onLyrics.mock.calls).toEqual([[true], [false]]);
});

it('disables both lyrics controls when lyrics are unavailable', async () => {
  const { player, onLyrics } = renderPlayer({ lyrics: { status: 'unavailable' } });
  await act(async () => {});
  for (const button of player.getAllByRole('button', { name: showLabel })) {
    expect(button.disabled).toBe(true);
    expect(button.getAttribute('aria-description')).toBe(t('暂无歌词'));
    fireEvent.click(button);
  }
  expect(player.queryByRole('region', { name: t('歌词') })).toBeNull();
  expect(onLyrics).not.toHaveBeenCalled();
});

it('keeps the existing layout and lyrics preference when the phone media query stops matching', async () => {
  const { dialog, player, rotate } = renderPlayer({ matches: false, multiple: true });
  const footer = dialog.querySelector('.now-footer');
  const toggle = await within(footer).findByRole('button', { name: t('歌词') });
  const header = dialog.querySelector('.modal-header');
  expect(within(header).getByRole('combobox', { name: t('切换播放器') })).toBeTruthy();
  expect(player.getByText(track.album)).toBeTruthy();
  expect(player.getByText('4:20')).toBeTruthy();
  expect(dialog.querySelector('.now-phone-cover')).toBeNull();

  fireEvent.click(toggle);
  expect(player.getByRole('region', { name: t('歌词') })).toBeTruthy();
  expect(player.getByRole('slider', { name: t('系统主音量') })).toBeTruthy();
  rotate(true);
  expect(dialog.querySelector('.now-footer')).toBeNull();
  expect(player.getAllByRole('button', { name: hideLabel })).toHaveLength(2);
  expect(player.queryByRole('slider', { name: t('系统主音量') })).toBeNull();
  rotate(false);
  expect(within(dialog.querySelector('.now-footer')).getByRole('button', { name: t('歌词') })
    .getAttribute('aria-pressed')).toBe('true');
  expect(player.getByRole('slider', { name: t('系统主音量') })).toBeTruthy();
});

it('closes from a tap, a downward swipe on the grab bar, or Escape', async () => {
  const { player, onClose } = renderPlayer();
  const grab = player.getByRole('button', { name: t('关闭播放器') });
  fireEvent.click(grab);
  const touch = { pointerType: 'touch', pointerId: 1, isPrimary: true, clientX: 40 };
  fireEvent.pointerDown(grab, { ...touch, clientY: 18 });
  fireEvent.pointerUp(grab, { ...touch, clientY: 85 });
  fireEvent.click(grab, { detail: 1 });
  expect(onClose).toHaveBeenCalledTimes(2);
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(onClose).toHaveBeenCalledTimes(3);
  await waitFor(() => expect(player.getAllByRole('button', { name: showLabel }).every((button) => !button.disabled)).toBe(true));
});
