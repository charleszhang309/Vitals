import { render, screen, within } from '@testing-library/react';
import { expect, it } from 'vitest';
import { NowPlaying } from '../src/ControlPage.jsx';
import { t } from '../src/i18n/messages.js';

it('keeps the player open with its transport disabled when a track omits actions', () => {
  const track = { title: 'Untitled recording', status: 'paused' };
  render(<NowPlaying media={{ track, sessions: [track] }} sound={{ available: false }} />);

  const player = within(screen.getByRole('dialog', { name: t('正在播放') }));
  expect(player.getByRole('heading', { name: track.title })).toBeTruthy();
  for (const label of [t('上一首'), t('播放'), t('下一首')]) {
    expect(player.getByRole('button', { name: label }).disabled).toBe(true);
  }
});
