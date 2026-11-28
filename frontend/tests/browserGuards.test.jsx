import { act, fireEvent, render, renderHook, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { Modal } from '../src/ui.jsx';
import { randomId } from '../src/randomId.js';
import { deckSlots, fitsDeckGrid } from '../src/deckLayout.js';
import { useTelemetry } from '../src/useTelemetry.js';

describe('browser guards', () => {
  it('keeps a fallback dialog open and restores the previous Escape handler when closed', () => {
    const outerClose = vi.fn();
    const show = vi.fn(() => { throw new DOMException('unavailable'); });
    vi.stubGlobal('HTMLDialogElement', window.HTMLDialogElement);
    const saved = Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, 'showModal');
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value: show });
    function Dialogs({ inner }) {
      return <>
        <Modal key="first" id="first" title="First" onClose={outerClose} />
        {inner && <Modal key="next" id="next" title="Next" onClose={() => {}} />}
      </>;
    }
    try {
      const { rerender } = render(<Dialogs inner />);
      expect(screen.getByRole('dialog', { name: 'Next' }).open).toBe(true);
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(outerClose).not.toHaveBeenCalled();
      rerender(<Dialogs inner={false} />);
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(outerClose).toHaveBeenCalledOnce();
    } finally {
      if (saved) Object.defineProperty(HTMLDialogElement.prototype, 'showModal', saved);
      else delete HTMLDialogElement.prototype.showModal;
    }
  });

  it('uses the default grid dimensions for display and refuses to save unknown grids', () => {
    const scene = { grid: 'unknown', tiles: [] };
    expect(deckSlots(scene)).toEqual([0, 1, 2, 3, 4, 5]);
    expect(fitsDeckGrid(scene)).toBe(false);
  });

  it('generates a v4 UUID using random bytes without randomUUID', () => {
    const getRandomValues = vi.fn((bytes) => bytes.fill(255));
    vi.stubGlobal('crypto', { getRandomValues });
    expect(randomId()).toBe('ffffffff-ffff-4fff-bfff-ffffffffffff');
    expect(getRandomValues).toHaveBeenCalledOnce();
  });

  it('backs off and cancels pending reconnects when WebSocket construction fails', () => {
    vi.useFakeTimers();
    const attempt = vi.fn();
    vi.stubGlobal('WebSocket', class { constructor() { attempt(); throw new Error('blocked'); } });
    try {
      const { result, unmount } = renderHook(() => useTelemetry());
      expect(result.current.connection).toBe('offline');
      act(() => vi.advanceTimersByTime(750));
      expect(attempt).toHaveBeenCalledTimes(2);
      unmount();
      act(() => vi.advanceTimersByTime(15_000));
      expect(attempt).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});
