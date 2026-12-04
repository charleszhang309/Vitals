import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App.jsx';
import ErrorBoundary, { CrashNotice } from './ErrorBoundary.jsx';
import { I18nProvider } from './i18n/index.jsx';
import { reloadOnce } from './lazyWithRetry.js';
import './styles.css';
import './views.css';

// Optional chunks fall back on their own (refractive glass → classic glass); never reload the app for them.
const OPTIONAL_CHUNKS = /GlisseGlass/;

window.addEventListener('vite:preloadError', (event) => {
  event.preventDefault();
  if (OPTIONAL_CHUNKS.test(String(event.payload?.message ?? event.payload ?? ''))) return;
  reloadOnce();
});
window.addEventListener('error', (event) => console.error('[Vitals] Window error', event.error ?? event.message));
window.addEventListener('unhandledrejection', (event) => console.error('[Vitals] Unhandled rejection', event.reason));

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <ErrorBoundary fallback={({ chunk }) => <CrashNotice chunk={chunk} fullViewport reloadOnly />}>
      <I18nProvider><App /></I18nProvider>
    </ErrorBoundary>
  </StrictMode>
);
