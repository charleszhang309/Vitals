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
    expect(invoke).toHaveBeenCalledExactlyOnceWith('request_receipt_code');
    expect(fetch).toHaveBeenCalledWith('/api/scratchpad/device-session', expect.objectContaining({
      method: 'POST', credentials: 'include', redirect: 'error', mode: 'same-origin',
      body: JSON.stringify(grant),
    }));
    expect(refreshed).toHaveBeenCalledOnce();
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    await vi.advanceTimersByTimeAsync(999);
    expect(invoke).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(invoke).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(2000);
    window.dispatchEvent(new Event('vitals-receipt-rejected'));
    await vi.advanceTimersByTimeAsync(60000);
    expect(invoke).toHaveBeenCalledTimes(3);
    expect(refreshed).toHaveBeenCalledOnce();
  } finally {
    window.removeEventListener('vitals-scratchpad-change', refreshed);
    vi.useRealTimers();
  }
});
