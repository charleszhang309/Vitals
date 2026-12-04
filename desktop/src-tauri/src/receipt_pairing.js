(() => {
  if (window !== window.top || window.__vitalsReceiptPairing) return;
  const invoke = window.__TAURI__?.core?.invoke;
  if (!invoke) return;
  window.__vitalsReceiptPairing = true;
  let running = false;
  let attempts = 0;

  async function pair() {
    if (running) return;
    running = true;
    try {
      while (attempts < 3) {
        const attempt = attempts++;
        if (attempt) await new Promise(resolve => setTimeout(resolve, 1000 * 2 ** (attempt - 1)));
        try {
          const grant = await invoke('request_receipt_code');
          const response = await fetch('/api/scratchpad/device-session', {
            method: 'POST', mode: 'same-origin', credentials: 'include', redirect: 'error',
            headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(grant),
            signal: AbortSignal.timeout(5000),
          });
          if (response.status === 204) {
            window.dispatchEvent(new Event('vitals-scratchpad-change'));
            break;
          }
        } catch { /* The hub or the local agent may still be starting. */ }
      }
    } finally {
      running = false;
    }
  }

  window.addEventListener('vitals-receipt-rejected', pair);
  pair();
})();
