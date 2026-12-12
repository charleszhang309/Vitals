import { useDeferredValue, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { RefreshCw, Search } from 'lucide-react';
import { httpUrl, request } from './api.js';
import { t } from './i18n/messages.js';
import { IconButton, Modal } from './ui.jsx';
import useResource from './useOverviewResource.js';

export const APP_ICON_RE = /^app:[a-z0-9]{8,64}$/;

export function appIconUrl(target, id, revision) {
  const query = new URLSearchParams({ target, id });
  if (revision) query.set('revision', revision);
  return httpUrl(`/api/apps/icon?${query}`).href;
}

const iconWaits = new Map();
const initialApps = { apps: null, error: '', loading: true, iconStatus: 'pending' };

function watchIcons(target, revision) {
  const path = `/api/apps/icons-ready?${new URLSearchParams({ target, revision })}`;
  let wait = iconWaits.get(path);
  const forget = () => {
    if (iconWaits.get(path) === wait) iconWaits.delete(path);
  };
  if (!wait) {
    const controller = new AbortController();
    wait = { controller, listeners: 0, promise: request(path, { signal: controller.signal, timeoutMs: 45_000 }) };
    iconWaits.set(path, wait);
    wait.promise.then(forget, forget);
  }
  wait.listeners++;
  let released = false;
  return {
    promise: wait.promise,
    release() {
      if (released) return;
      released = true;
      if (--wait.listeners === 0) {
        forget();
        wait.controller.abort();
      }
    },
  };
}

/** Peripheral batteries for one host, refreshed every minute while shown. */
export function usePeripherals(target, enabled = true) {
  const { data, error } = useResource(`/api/peripherals?target=${encodeURIComponent(target)}`, 60_000, Boolean(target) && enabled);
  return { devices: data?.devices ?? null, error };
}

/** Installed apps on a host. The hub caches for 10 minutes; `rescan` asks it to look again. */
export function useApps(target, enabled = true) {
  const [state, setState] = useState(initialApps);
  const [reload, setReload] = useState(null);
  const checkIconRevision = useRef(null);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const refresh = reload?.target === target && reload.refresh;
    const rechecking = reload?.target === target && !reload.refresh;
    let unwatch;
    setState((current) => current.target === target ? { ...current, error: '', loading: true } : { ...initialApps, target });
    async function load(refresh) {
      while (!controller.signal.aborted) {
        const path = `/api/apps?target=${encodeURIComponent(target)}${refresh ? '&refresh=1' : ''}`;
        const result = await request(path, { signal: controller.signal, timeoutMs: 45_000 });
        if (controller.signal.aborted) return;
        const { revision, icon_status: iconStatus = 'ready' } = result;
        const loaded = { target, apps: result.apps ?? [], error: '', loading: false, revision };
        setState({ ...loaded, iconStatus });
        if (iconStatus !== 'pending' || !revision) return;
        const watch = watchIcons(target, revision);
        unwatch = watch.release;
        let status;
        try {
          ({ status } = await watch.promise);
        } catch {
          status = 'failed';
        } finally {
          watch.release();
          unwatch = undefined;
        }
        if (controller.signal.aborted) return;
        if (status !== 'superseded') {
          setState({ ...loaded, iconStatus: status });
          return;
        }
        refresh = false;
      }
    }
    load(refresh).catch((error) => {
      if (controller.signal.aborted) return;
      setState((current) => rechecking && current.target === target && current.apps !== null ? { ...current, loading: false }
        : { ...initialApps, target, error: error.message, loading: false });
    });
    return () => {
      controller.abort();
      unwatch?.();
    };
  }, [target, reload, enabled]);

  const { target: loadedTarget, revision, iconStatus, loading } = state;
  // A lazy image can fail as soon as the ready catalog commits.
  useLayoutEffect(() => {
    if (!enabled || target !== loadedTarget || !revision || iconStatus !== 'ready' || loading) return;
    let active = true;
    let probe;
    let queued = false;
    checkIconRevision.current = async () => {
      if (probe) {
        queued = true;
        return;
      }
      do {
        queued = false;
        const watch = probe = watchIcons(target, revision);
        try {
          const { status } = await watch.promise;
          if (active && status === 'superseded') {
            checkIconRevision.current = null;
            setReload({ target, refresh: false });
            return;
          }
        } catch {
          // Leave the icon fallback in place if readiness can't be checked.
        } finally {
          watch.release();
          probe = undefined;
        }
      } while (active && queued);
    };
    return () => {
      active = false;
      checkIconRevision.current = null;
      probe?.release();
    };
  }, [target, loadedTarget, revision, iconStatus, loading, enabled]);
  return { ...(state.target === target ? state : initialApps),
    rescan: () => setReload({ target, refresh: true }), checkIconRevision: () => checkIconRevision.current?.() };
}

function AppIcon({ target, app, revision, ready, onError }) {
  const [failed, setFailed] = useState(false);
  return <span className="app-picker-icon" aria-hidden="true">
    {failed || !ready ? <span>{app.name.slice(0, 1)}</span>
      : <img src={appIconUrl(target, app.id, revision)} alt="" loading="lazy" decoding="async" onError={() => {
        setFailed(true);
        // Image errors don't expose the HTTP status. Check whether the revision was superseded.
        onError();
      }} />}
  </span>;
}

/** Searchable list of the target host's installed apps; one tap returns the app. */
export function AppPickerList({ target, targetName, onPick, onClose, inventory, identities = false, foreground, conflict }) {
  const id = useId();
  const { apps, error, loading, rescan, revision, iconStatus, checkIconRevision } = inventory;
  const [query, setQuery] = useState('');
  const search = useDeferredValue(query.trim().toLocaleLowerCase());
  const matches = (name, identity) => [name, identity].some((value) => value?.toLocaleLowerCase().includes(search));
  const shown = (apps ?? []).filter((app) => (!identities || app.foreground_id) && matches(app.name, app.foreground_id));
  return <Modal id={id} title={t('选择 {p1} 上的应用', { p1: targetName })} className="app-picker" onClose={onClose}
    headerActions={<IconButton label={t('重新扫描应用')} disabled={loading} onClick={rescan}>
      <RefreshCw size={17} aria-hidden="true" /></IconButton>}>
    <label className="app-picker-search">
      <Search size={16} aria-hidden="true" />
      <input type="search" autoFocus placeholder={t('搜索应用')} aria-label={t('搜索应用')} value={query}
        onChange={(event) => setQuery(event.target.value)} />
    </label>
    {foreground && matches(foreground.name, foreground.app) && <div>
      <strong>{t('当前前台应用')}</strong>
      <ul className="app-picker-list"><li><button type="button" onClick={() => onPick({ name: foreground.name, foreground_id: foreground.app })}>
        {foreground.name}</button></li></ul>
    </div>}
    {conflict && <p className="feedback error" role="alert">{conflict}</p>}
    {error ? <p className="feedback error" role="alert">{t(error)}</p>
      : loading && !apps ? <p className="muted app-picker-state" role="status">{t('正在读取应用列表…')}</p>
      : !shown.length ? <p className="muted app-picker-state" role="status">{t(apps?.length ? '没有匹配的应用' : '这台设备没有可启动的应用')}</p>
      : <ul className="app-picker-list" aria-label={t('应用')}>
        {shown.map((app) => <li key={app.id}>
          <button type="button" onClick={() => onPick(app)}>
            <AppIcon key={revision} target={target} app={app} revision={revision} ready={iconStatus === 'ready'}
              onError={checkIconRevision} />
            <span className="app-picker-name">{app.name}</span>
            {app.running && <span className="app-picker-running" aria-label={t('正在运行')} />}
          </button>
        </li>)}
      </ul>}
  </Modal>;
}

/** Fetches a target-scoped list for an editor field (displays, audio sessions, peripherals, AI sources). */
export function useTargetList(path, enabled = true) {
  const { data } = useResource(path, 30_000, enabled);
  return data;
}
