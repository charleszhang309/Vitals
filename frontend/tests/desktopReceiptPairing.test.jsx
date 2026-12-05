import { expect, it, vi } from 'vitest';

it('redeems on load, retries rejection with backoff, and stops after three attempts', async () => {
  vi.useFakeTimers();
  const grant = { target: 'mac-studio', code: 'abcdef0123456789' };
  const invoke = vi.fn().mockResolvedValueOnce(grant).mockResolvedValueOnce(grant)
    .mockRejectedValue(new Error('offline'));
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 204 }))
    .mockResolvedValueOnce(new Response(null, { status: 403 }));
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  vi.stubGlobal('fetch', fetch);
  const refreshed = vi.fn();
  window.addEventListener('vitals-scratchpad-change', refreshed);
  try {
    await import('../../desktop/src-tauri/src/receipt_pairing.js');
    await vi.advanceTimersByTimeAsync(0);
    expect(invoke).toHaveBeenCalledExactlyOnceWith('request_receipt_code', { newEpisode: true });
    expect(fetch).toHaveBeenCalledWith('/api/scratchpad/device-session', expect.objectContaining({
      method: 'POST', credentials: 'include', redirect: 'error', mode: 'same-origin',
      body: JSON.stringify(grant),
    }));
    expect(refreshed).toHaveBeenCalledOnce();
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    await vi.advanceTimersByTimeAsync(2999);
    expect(invoke).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(invoke).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(3000);
    expect(invoke).toHaveBeenCalledTimes(4);
    await vi.advanceTimersByTimeAsync(60000);
    expect(invoke).toHaveBeenCalledTimes(4);
    invoke.mockResolvedValueOnce(grant);
    fetch.mockResolvedValueOnce(new Response(null, { status: 204 }));
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    await vi.advanceTimersByTimeAsync(0);
    expect(invoke).toHaveBeenCalledTimes(5);
    expect(refreshed).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener('vitals-scratchpad-change', refreshed);
    vi.useRealTimers();
  }
});
