export function logWindowError(event) {
  const message = event.message || event.error?.message;
  if (message === 'ResizeObserver loop completed with undelivered notifications.'
    || message === 'ResizeObserver loop completed with undelivered notifications'
    || message === 'ResizeObserver loop limit exceeded') return;
  console.error('[Vitals] Window error', event.error ?? event.message);
}
