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
const semver = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([\w.-]+))?(?:\+[\w.-]+)?$/;
const emptyCheck = { at: 0, result: null };

function compareVersions(left, right) {
  const a = semver.exec(left ?? '');
  const b = semver.exec(right ?? '');
  if (!a || !b) return null;
  for (let part = 1; part <= 3; part += 1) {
    if (a[part] !== b[part]) return Number(a[part]) - Number(b[part]);
  }
  if (!a[4] || !b[4]) return Number(!a[4]) - Number(!b[4]);
  const first = a[4].split('.');
  const second = b[4].split('.');
  for (let part = 0; part < Math.min(first.length, second.length); part += 1) {
    if (first[part] === second[part]) continue;
    const firstNumeric = /^\d+$/.test(first[part]);
    const secondNumeric = /^\d+$/.test(second[part]);
    if (firstNumeric && secondNumeric) return Number(first[part]) - Number(second[part]);
    if (firstNumeric !== secondNumeric) return firstNumeric ? -1 : 1;
    return first[part] < second[part] ? -1 : 1;
  }
  return first.length - second.length;
}

function forIdentity(release, channel, version, matchingInstaller) {
  if (!release) return null;
  const comparison = compareVersions(release.latest_build ?? release.latest_version, version);
  return { ...release, channel, current_version: version,
    has_update: comparison === null ? release.current_version === version && release.has_update === true : comparison > 0,
    download_url: matchingInstaller ? release.download_url : release.release_url };
}

function readStoredCheck(key) {
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    return Number.isFinite(saved?.at) ? saved : null;
  } catch {
    return null;
  }
}

function readCheck(channel, version, platform, legacyMatches, matchingInstaller) {
  const scoped = readStoredCheck(`${CHECK_STORAGE}-${channel}`);
  if (scoped?.version === version && scoped.platform === platform) return scoped;
  // Older results were computed for the Hub, including their installer and throttle.
  if (!legacyMatches) return emptyCheck;
  const legacy = channel === 'stable' ? readStoredCheck(CHECK_STORAGE) : null;
  const saved = [scoped, legacy].find((record) => record && !record.version && (!record.result || record.result.current_version === version));
  return saved ? { at: saved.at, result: forIdentity(saved.result, channel, version, matchingInstaller) } : emptyCheck;
}

function writeCheck(channel, value) {
  try {
    localStorage.setItem(`${CHECK_STORAGE}-${channel}`, JSON.stringify(value));
  } catch {
    // The in-memory check record still throttles this page.
  }
}

export function useReleaseUpdates(enabled, channel, releaseIdentity) {
  const { currentVersion: version, shown, local, identity } = releaseIdentity;
  const ready = Boolean(window.__VITALS_DESKTOP_PLATFORM__) && releaseIdentity.ready;
  const clientArch = { x86_64: 'x64', aarch64: 'arm64', x86: 'x86' }[local?.architecture] ?? local?.architecture;
  const hubArch = identity?.architecture;
  // Cache an installer only for the client and hub pair used to choose it.
  const platform = JSON.stringify([shown?.platform, clientArch, identity?.platform, hubArch]);
  const hubPlatform = identity?.platform;
  const matchingInstaller = Boolean(local?.platform && local.platform === hubPlatform && clientArch && clientArch === hubArch);
  const legacyMatches = !local || (matchingInstaller && identity?.version === version);
  const [checks, setChecks] = useState({});
  const records = useRef({});
  const keyFor = (target) => JSON.stringify([target, version, platform]);
  const check = useCallback(async (target = channel, automatic = false) => {
    if (!ready) return;
    const key = JSON.stringify([target, version, platform]);
    if (records.current[key]?.busy) return;
    const publish = (record) => {
      records.current = { ...records.current, [key]: record };
      setChecks(records.current);
    };
    const stored = readCheck(target, version, platform, legacyMatches, matchingInstaller);
    const current = stored.at > (records.current[key]?.at ?? 0) ? stored : records.current[key] ?? emptyCheck;
    const now = Date.now();
    if (automatic && now - current.at < DAY && now >= current.at) {
      if (current === stored) publish(stored);
      return;
    }
    const pending = { at: now, version, platform, result: current.result };
    writeCheck(target, pending);
    publish({ ...pending, busy: true });
    try {
      const release = await request(`/api/system/update/check?channel=${target}`);
      const completed = { ...pending, result: forIdentity(release, target, version, matchingInstaller) };
      const latest = readStoredCheck(`${CHECK_STORAGE}-${target}`);
      if (!latest || (latest.at === now && latest.version === version && latest.platform === platform)) writeCheck(target, completed);
      publish(completed);
    } catch (failure) {
      publish({ ...pending, error: automatic ? '' : failure.message });
    }
  }, [channel, ready, version, platform, legacyMatches, matchingInstaller]);

  useEffect(() => {
    if (!enabled || !ready) return undefined;
    const automatic = () => { if (!document.hidden) check(channel, true); };
    automatic();
    const timer = window.setInterval(automatic, 60 * 60 * 1000);
    document.addEventListener('visibilitychange', automatic);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', automatic);
    };
  }, [channel, check, enabled, ready]);

  const record = ready ? checks[keyFor(channel)] ?? readCheck(channel, version, platform, legacyMatches, matchingInstaller) : emptyCheck;
  return { ...record, check, ready };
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
  const ready = hubReady && (typeof invoke !== 'function' || localReady);
  return { local, identity, shown, currentVersion, ready, defaultChannel: betaVersion.test(currentVersion) ? 'beta' : 'stable' };
}

export function AboutSettings({ updates, releaseIdentity, enabled, onToggle, channel, onChannel }) {
  const { result: release, busy, error, check, ready } = updates;
  const { local, identity, shown, currentVersion } = releaseIdentity;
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
    {window.__VITALS_DESKTOP_PLATFORM__ && <section className="settings-subsection about-updates">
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
        <Segmented id="update-channel" label={t('更新渠道')} options={channels} value={channel} onChange={onChannel} disabled={!ready} />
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
    </section>}
  </div>;
}
