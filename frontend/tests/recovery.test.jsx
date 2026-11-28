// @vitest-environment jsdom
import { Suspense } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ErrorBoundary, { CrashNotice } from '../src/ErrorBoundary.jsx';
import { getLocale, setLocale } from '../src/i18n/messages.js';
import { lazyWithRetry, reloadOnce } from '../src/lazyWithRetry.js';

function Broken({ error }) {
  throw error;
}

describe('component recovery', () => {
  let originalLocale;
  beforeEach(() => {
    originalLocale = getLocale();
    setLocale('zh-CN');
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => {
    cleanup();
    setLocale(originalLocale);
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('renders a notice for the broken child and remounts it on retry', () => {
    const onReset = vi.fn();
    const boundary = (child) => <ErrorBoundary onReset={onReset}>{child}</ErrorBoundary>;
    const { rerender } = render(boundary(<Broken error={new Error('test failure')} />));
    expect(screen.getByRole('heading', { name: '此部分出现问题' })).toBeTruthy();
    expect(console.error).toHaveBeenCalledWith('[Vitals] Component error', expect.any(Error), expect.any(String));
    rerender(boundary(<p>Recovered</p>));
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(onReset).toHaveBeenCalledOnce();
    expect(screen.getByText('Recovered')).toBeTruthy();
  });

  it('resets when a key value changes and retains the notice for equivalent keys', () => {
    const onReset = vi.fn();
    const content = (key, child) => <ErrorBoundary resetKeys={[key]} onReset={onReset}>{child}</ErrorBoundary>;
    const { rerender } = render(content('today', <Broken error={new Error('test failure')} />));
    rerender(content('today', <p>Ready</p>));
    expect(screen.queryByText('Ready')).toBeNull();
    rerender(content('control', <p>Ready</p>));
    expect(screen.getByText('Ready')).toBeTruthy();
    expect(onReset).toHaveBeenCalledOnce();
  });

  it.each([
    Object.assign(new Error('old version'), { name: 'ChunkLoadError' }),
    new TypeError('Failed to fetch dynamically imported module: /assets/old.js'),
    new TypeError('Importing a module script failed.'),
    new TypeError('error loading dynamically imported module'),
  ])('offers a reload when an import fails (%s)', (error) => {
    render(<ErrorBoundary><Broken error={error} /></ErrorBoundary>);
    expect(screen.getByText(/Vitals 已更新/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新加载' }).classList.contains('primary-button')).toBe(true);
    expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
  });

  it('offers just reload at the root', () => {
    render(<CrashNotice fullViewport reloadOnly />);
    expect(screen.getAllByRole('button')).toHaveLength(1);
    expect(screen.getByRole('button', { name: '重新加载' })).toBeTruthy();
  });

  it.each(['rejection', 'cancelled preload'])('retries a %s once after 400 ms and reports a ChunkLoadError', async (failure) => {
    vi.useFakeTimers();
    const factory = failure === 'rejection'
      ? vi.fn().mockRejectedValue(new TypeError('fetch failed'))
      : vi.fn().mockResolvedValue(undefined);
    const Feature = lazyWithRetry(factory, 'test feature');
    let caught;
    await act(async () => {
      render(<ErrorBoundary fallback={(state) => {
        caught = state.error;
        return <CrashNotice {...state} />;
      }}><Suspense fallback={null}><Feature /></Suspense></ErrorBoundary>);
    });
    await act(() => vi.advanceTimersByTimeAsync(399));
    expect(factory).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(factory).toHaveBeenCalledTimes(2);
    expect(caught?.name).toBe('ChunkLoadError');
    expect(screen.getByText(/Vitals 已更新/)).toBeTruthy();
  });

  it('renders the feature when its second import succeeds', async () => {
    vi.useFakeTimers();
    const factory = vi.fn().mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue({ default: () => <p>Online</p> });
    const Feature = lazyWithRetry(factory, 'test feature');
    await act(async () => {
      render(<ErrorBoundary><Suspense fallback={null}><Feature /></Suspense></ErrorBoundary>);
    });
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByText('Online')).toBeTruthy();
    expect(factory).toHaveBeenCalledTimes(2);
  });
});

describe('automatic chunk reload', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('uses the tab timestamp across reloads and allows another after 30 seconds', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-06-01T00:00:00Z'));
    const reload = vi.fn();
    const sessionStorage = window.sessionStorage;
    sessionStorage.clear();
    vi.stubGlobal('window', { sessionStorage, location: { reload } });
    expect(reloadOnce()).toBe(true);
    expect(sessionStorage.getItem('vitals.chunk-reload-at')).toBe(String(Date.now()));
    vi.advanceTimersByTime(29_999);
    expect(reloadOnce()).toBe(false);
    expect(reload).toHaveBeenCalledOnce();
    vi.advanceTimersByTime(1);
    expect(reloadOnce()).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it.each(['access', 'read', 'write'])('keeps manual recovery available when storage %s throws', (operation) => {
    const reload = vi.fn();
    const fail = () => { throw new Error('storage disabled'); };
    vi.stubGlobal('window', {
      get sessionStorage() {
        if (operation === 'access') return fail();
        return { getItem: operation === 'read' ? fail : () => null, setItem: fail };
      },
      location: { reload },
    });
    expect(reloadOnce()).toBe(false);
    expect(reloadOnce()).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});
