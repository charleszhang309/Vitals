import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import App from './App.jsx';
import ErrorBoundary, { CrashNotice } from './ErrorBoundary.jsx';
import { I18nProvider } from './i18n/index.jsx';
import { reloadOnce } from './lazyWithRetry.js';
import './styles.css';
import './views.css';

window.addEventListener('vite:preloadError', (event) => {
  event.preventDefault();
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
