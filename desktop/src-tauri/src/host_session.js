(() => {
  if (window !== window.top || window.__vitalsHostPairing || !['/', '/index.html'].includes(location.pathname)) return;
  const invoke = window.__TAURI__?.core?.invoke;
  if (!invoke) return;
  window.__vitalsHostPairing = true;
  const options = { mode: 'same-origin', credentials: 'include', redirect: 'error', cache: 'no-store' };
  (async () => {
    let refreshNeeded = false;
    for (let attempt = 0; attempt < 3; attempt++) {
      if (attempt) await new Promise(resolve => setTimeout(resolve, attempt * 1000));
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 5000);
      try {
        const code = await invoke('request_host_code');
        const result = await fetch('/api/host/session', {
          ...options, method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code }), signal: controller.signal,
        });
        if (!result.ok) continue;
        const proof = result.headers.get('X-Vitals-Host-Proof');
        if (proof && localStorage.getItem('vitals.hostProof') !== proof) {
          localStorage.setItem('vitals.hostProof', proof);
          refreshNeeded = true;
        }
        refreshNeeded ||= result.headers.has('X-Vitals-New-Session');
        if (refreshNeeded) {
          const info = await fetch('/api/system/info', { ...options, headers: proof ? { 'X-Vitals-Host-Proof': proof } : {}, signal: controller.signal });
          if (!info.ok || !(await info.json()).host_session) continue;
          location.reload();
        }
        return;
      } catch { /* Retry only during this document's initial pairing. */ }
      finally { clearTimeout(timer); }
    }
  })();
})();
