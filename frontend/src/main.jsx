import { logWindowError } from './windowErrors.js';
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App.jsx';
import ErrorBoundary, { CrashNotice } from './ErrorBoundary.jsx';
import { I18nProvider } from './i18n/index.jsx';
import { isLoopbackHostname, rememberHostProof } from './api.js';
import './styles.css';
import './views.css';

window.addEventListener('error', logWindowError);
window.addEventListener('unhandledrejection', (event) => console.error('[Vitals] Unhandled rejection', event.reason));

async function redeemHostFragment() {
  const url = new URL(location.href);
  const fragment = new URLSearchParams(url.hash.slice(1));
  if (!fragment.has('host')) return;
  const code = fragment.get('host');
  function clearCode() {
    const current = new URL(location.href);
    const params = new URLSearchParams(current.hash.slice(1));
    if (params.get('host') !== code) return;
    params.delete('host');
    current.hash = params.toString();
    history.replaceState(history.state, '', current);
  }
  // A copied fragment must never be posted to a remote dashboard or a redirect.
  if (!isLoopbackHostname(url.hostname)) {
    clearCode();
    return;
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch('/api/host/session', {
      method: 'POST', mode: 'same-origin', credentials: 'include', redirect: 'error',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code }),
      signal: controller.signal,
    });
    const proof = response.ok && response.headers.get('X-Vitals-Host-Proof');
    if (proof) rememberHostProof(url.origin, proof);
    if (response.ok || (response.status >= 400 && response.status < 500 &&
        ![408, 425, 429].includes(response.status))) clearCode();
  } catch { /* Keep the link available for a reload after a transport failure. */ }
  finally { clearTimeout(timer); }
}

redeemHostFragment().then(() => createRoot(document.getElementById('root')).render(
  <StrictMode>
    <ErrorBoundary fallback={({ chunk }) => <CrashNotice chunk={chunk} fullViewport reloadOnly />}>
      <I18nProvider><App /></I18nProvider>
    </ErrorBoundary>
  </StrictMode>
));
