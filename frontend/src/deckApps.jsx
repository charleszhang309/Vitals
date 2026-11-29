import { useDeferredValue, useEffect, useId, useState } from 'react';
import { RefreshCw, Search } from 'lucide-react';
import { httpUrl, request } from './api.js';
import { t } from './i18n/messages.js';
import { IconButton, Modal } from './ui.jsx';
import useResource from './useOverviewResource.js';

export const APP_ICON_RE = /^app:[a-z0-9]{8,64}$/;

export function appIconUrl(target, id) {
  return httpUrl(`/api/apps/icon?target=${encodeURIComponent(target)}&id=${encodeURIComponent(id)}`).href;
}

/** Peripheral batteries for one host, refreshed every minute while shown. */
export function usePeripherals(target, enabled = true) {
  const { data, error } = useResource(`/api/peripherals?target=${encodeURIComponent(target)}`, 60_000, Boolean(target) && enabled);
  return { devices: data?.devices ?? null, error };
}

/** Installed apps on a host. The hub caches for 10 minutes; `rescan` asks it to look again. */
function useApps(target) {
  const [state, setState] = useState({ apps: null, error: '', loading: true });
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setState((current) => ({ ...current, error: '', loading: true }));
    request(`/api/apps?target=${encodeURIComponent(target)}${version ? '&refresh=1' : ''}`, { signal: controller.signal, timeoutMs: 45_000 })
      .then((result) => setState({ apps: result.apps ?? [], error: '', loading: false }))
      .catch((error) => { if (!controller.signal.aborted) setState({ apps: null, error: error.message, loading: false }); });
    return () => controller.abort();
  }, [target, version]);
  return { ...state, rescan: () => setVersion((value) => value + 1) };
}

function AppIcon({ target, app }) {
  const [failed, setFailed] = useState(false);
  return <span className="app-picker-icon" aria-hidden="true">
    {failed ? <span>{app.name.slice(0, 1)}</span>
      : <img src={appIconUrl(target, app.id)} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />}
  </span>;
}

/** Searchable list of the target host's installed apps; one tap returns the app. */
export function AppPicker({ target, targetName, onPick, onClose }) {
  const id = useId();
  const { apps, error, loading, rescan } = useApps(target);
  const [query, setQuery] = useState('');
  const search = useDeferredValue(query.trim().toLocaleLowerCase());
  const shown = (apps ?? []).filter((app) => !search || app.name.toLocaleLowerCase().includes(search));
  return <Modal id={id} title={t('选择 {p1} 上的应用', { p1: targetName })} className="app-picker" onClose={onClose}
    headerActions={<IconButton label={t('重新扫描应用')} disabled={loading} onClick={rescan}>
      <RefreshCw size={17} aria-hidden="true" /></IconButton>}>
    <label className="app-picker-search">
      <Search size={16} aria-hidden="true" />
      <input type="search" autoFocus placeholder={t('搜索应用')} aria-label={t('搜索应用')} value={query}
        onChange={(event) => setQuery(event.target.value)} />
    </label>
    {error ? <p className="feedback error" role="alert">{t(error)}</p>
      : loading && !apps ? <p className="muted app-picker-state" role="status">{t('正在读取应用列表…')}</p>
      : !shown.length ? <p className="muted app-picker-state" role="status">{t(apps?.length ? '没有匹配的应用' : '这台设备没有可启动的应用')}</p>
      : <ul className="app-picker-list" aria-label={t('应用')}>
        {shown.map((app) => <li key={app.id}>
          <button type="button" onClick={() => onPick(app)}>
            <AppIcon target={target} app={app} />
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
