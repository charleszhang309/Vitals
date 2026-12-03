import { t } from './i18n/messages.js';
import { useCallback, useEffect, useRef, useState } from 'react';
import { Download, ExternalLink, RefreshCw } from 'lucide-react';
import { version as frontendVersion } from '../package.json';
import { httpUrl, request } from './api.js';
import { Button, Segmented } from './ui.jsx';

const REPOSITORY = 'https://github.com/charleszhang309/Vitals';
const CHECK_STORAGE = `vitals-release-check-${frontendVersion}`;
const DAY = 24 * 60 * 60 * 1000;
const channels = [
  { value: 'stable', get label() { return t('正式版'); } },
  { value: 'beta', get label() { return t('测试版'); } },
];
const betaVersion = /-beta\.\d+$/;

function readCheck(channel) {
  try {
    const saved = JSON.parse(localStorage.getItem(`${CHECK_STORAGE}-${channel}`));
    if (Number.isFinite(saved?.at)) return saved;
  } catch {
    // Browsers can restrict preference storage.
  }
  return { at: 0, result: null };
}

function writeCheck(channel, value) {
  try {
    localStorage.setItem(`${CHECK_STORAGE}-${channel}`, JSON.stringify(value));
  } catch {
    // The in-memory check record still throttles this page.
  }
}

export function useReleaseUpdates(enabled, channel) {
  const [initial] = useState(() => ({ stable: readCheck('stable'), beta: readCheck('beta') }));
  const [checks, setChecks] = useState(initial);
  const records = useRef(initial);
  const previousChannel = useRef(null);
  const check = useCallback(async (automatic = false) => {
    if (!channel || records.current[channel].busy) return;
    const publish = (record) => {
      records.current = { ...records.current, [channel]: record };
      setChecks(records.current);
    };
    const stored = readCheck(channel);
    const current = stored.at > records.current[channel].at ? stored : records.current[channel];
    const now = Date.now();
    if (automatic && now - current.at < DAY && now >= current.at) {
      if (current === stored) publish(stored);
      return;
    }
    writeCheck(channel, { at: now, result: current.result });
    publish({ at: now, result: current.result, busy: true });
    try {
      const release = await request(`/api/system/update/check?channel=${channel}`);
      const completed = { at: now, result: release };
      if (readCheck(channel).at <= now) writeCheck(channel, completed);
      publish(completed);
    } catch (failure) {
      publish({ at: now, result: current.result, error: automatic ? '' : failure.message });
    }
  }, [channel]);

  useEffect(() => {
    const switched = previousChannel.current && channel && previousChannel.current !== channel;
    previousChannel.current = channel;
    if (switched) check();
    if (!enabled || !channel) return undefined;
    const automatic = () => { if (!document.hidden) check(true); };
    if (!switched) automatic();
    const timer = window.setInterval(automatic, 60 * 60 * 1000);
    document.addEventListener('visibilitychange', automatic);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', automatic);
    };
  }, [channel, check, enabled]);

  return { ...checks[channel], check, ready: Boolean(channel) };
}

/** 3.5.0-beta.1 → "3.5.0 beta 1"; other versions unchanged. */
export function displayVersion(version) {
  const match = /^(\d+\.\d+\.\d+)-beta\.(\d+)$/.exec(version ?? '');
  return match ? `${match[1]} beta ${match[2]}` : version;
}

export function useReleaseIdentity(identity, hubReady) {
  const invoke = window.__TAURI__?.core?.invoke;
  const [local, setLocal] = useState(null);
  const [localReady, setLocalReady] = useState(false);
  useEffect(() => {
    if (typeof invoke !== 'function') return undefined;
    let active = true;
    // Desktop shells report their own version, so a remote-client Mac doesn't show the Windows hub's.
    invoke('app_info').then((info) => { if (active && info?.version) setLocal(info); }).catch(() => {}).finally(() => {
      if (active) setLocalReady(true);
    });
    return () => { active = false; };
  }, [invoke]);
  const shown = local ?? identity;
  const currentVersion = shown?.version || frontendVersion;
  const ready = Boolean(local) || ((typeof invoke !== 'function' || localReady) && hubReady);
  return { local, identity, shown, currentVersion, ready, defaultChannel: betaVersion.test(currentVersion) ? 'beta' : 'stable' };
}

export function AboutSettings({ updates, releaseIdentity, enabled, onToggle, channel, onChannel }) {
  const { result, busy, error, check, ready } = updates;
  const { local, identity, shown, currentVersion } = releaseIdentity;
  const release = result?.current_version === currentVersion ? result : null;
  const platformNames = { windows: 'Windows', macos: 'macOS', linux: 'Linux' };
  const platform = platformNames[shown?.platform];
  const hubDiffers = local && identity && (identity.version !== local.version || identity.platform !== local.platform);

  return <div className="settings-fields about-settings">
    <div className="about-app">
      <img src={httpUrl('/icon-192.png').href} alt="" width="54" height="54" />
      <div><h3>Vitals</h3>
        <p className="muted">v{displayVersion(currentVersion)}{platform ? ` · ${platform}` : ''}{shown?.desktop ? t(' · 桌面版') : ''}</p>
        {hubDiffers && <p className="muted">{t('已连接主机：v{p1} · {p2}', { p1: displayVersion(identity.version), p2: platformNames[identity.platform] ?? identity.platform })}</p>}
      </div>
    </div>
    <a className="button about-repository" href={REPOSITORY} target="_blank" rel="noopener noreferrer">
      <ExternalLink size={16} />{t('GitHub 仓库')}</a>
    <section className="settings-subsection about-updates">
      <div className="settings-row">
        <h3>{t('更新')}</h3>
        <Button onClick={() => check()} disabled={busy || !ready}><RefreshCw size={16} />{busy ? t('正在查找…') : t('查找更新')}</Button>
      </div>
      <label className="settings-row"><span>{t('自动检查更新')}</span>
        <input type="checkbox" role="switch" className="toggle-switch" checked={enabled}
          onChange={(event) => onToggle(event.target.checked)} />
      </label>
      <div className="settings-row">
        <span>{t('更新渠道')}</span>
        <Segmented id="update-channel" label={t('更新渠道')} options={channels} value={channel} onChange={onChannel} />
      </div>
      <p className="muted">{channel === 'beta' ? t('测试版会更早用上新功能，但可能不稳定。') : t('只接收正式发布的稳定版本。')}</p>
      {error && <p className="feedback error" role="alert">{error}</p>}
      {release?.has_update && <div className="about-release" role="status">
        <div className="flex flex-wrap items-center gap-2">
          <strong>{t('发现新版本 v{p1}', { p1: displayVersion(release.latest_version) })}</strong>
          {release.latest_prerelease && <span className="agent-version-badge text-xs">{t('测试版')}</span>}
        </div>
        {release.notes && <p className="about-notes">{release.notes}</p>}
        <a className="button" href={release.download_url} target="_blank" rel="noopener noreferrer">
          <Download size={16} />{release.download_url === release.release_url ? t('查看发布页') : t('下载安装包')}
        </a>
      </div>}
      {!error && release && !release.has_update && <p className="muted" role="status">
        {channel === 'stable' && betaVersion.test(currentVersion) ? t('当前运行的是测试版，正式版发布后会提示更新。')
          : release.latest_version ? t('已是最新版本') : t('GitHub 暂无公开发布版本')}
      </p>}
    </section>
  </div>;
}
