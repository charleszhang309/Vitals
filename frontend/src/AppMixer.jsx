import { useEffect, useRef, useState } from 'react';
import { Volume2, VolumeX } from 'lucide-react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { IconButton } from './ui.jsx';

/** Live per-app audio sessions on a host (Windows hub), polled while shown; changes apply optimistically. */
function useAppSessions(target, enabled) {
  const [sessions, setSessions] = useState(null);
  const [error, setError] = useState('');
  const local = useRef(new Map());
  const timers = useRef(new Map());
  useEffect(() => {
    if (!enabled) return undefined;
    const controller = new AbortController();
    async function load() {
      if (document.hidden) return;
      try {
        const result = await request(`/api/audio/apps?target=${encodeURIComponent(target)}`, { signal: controller.signal });
        // Keep values the user is still dragging instead of snapping back to the last reading.
        setSessions((result.sessions ?? []).map((item) => ({ ...item, ...local.current.get(item.app) })));
        setError('');
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
      }
    }
    load();
    const interval = window.setInterval(load, 3000);
    return () => { controller.abort(); window.clearInterval(interval); };
  }, [target, enabled]);
  useEffect(() => () => timers.current.forEach((timer) => window.clearTimeout(timer)), []);

  function change(app, patch, immediate = false) {
    local.current.set(app, { ...local.current.get(app), ...patch });
    setSessions((current) => current?.map((item) => item.app === app ? { ...item, ...patch } : item));
    window.clearTimeout(timers.current.get(app));
    timers.current.set(app, window.setTimeout(async () => {
      const pending = local.current.get(app);
      local.current.delete(app);
      try {
        const updated = await sendJson('POST', `/api/audio/apps/${encodeURIComponent(app)}?target=${encodeURIComponent(target)}`, pending);
        setSessions((current) => current?.map((item) => item.app === app ? updated : item));
      } catch (failure) {
        setError(failure.message);
      }
    }, immediate ? 0 : 160));
  }
  return { sessions, error, change };
}

/**
 * Per-app volume sliders and mute buttons, active sessions first.
 * As a Control page `panel` it stays hidden until at least one app has an audio session,
 * and keeps polling so it appears on its own once something plays.
 */
export default function AppMixer({ target = 'hub', enabled = true, panel = false, sessionsState }) {
  const own = useAppSessions(target, enabled && !sessionsState);
  const { sessions, error, change } = sessionsState ?? own;
  const shown = [...(sessions ?? [])].sort((a, b) => Number(b.active) - Number(a.active) || a.name.localeCompare(b.name));
  if (panel) {
    if (!sessions?.length) return null;
    return <section className="surface panel app-mixer-panel" aria-labelledby="mixer-heading">
      <div className="panel-header"><h2 id="mixer-heading">{t('应用音量')}</h2></div>
      <AppMixer target={target} enabled={false} sessionsState={{ sessions, error, change }} />
    </section>;
  }
  return <div className="app-mixer">
    {sessions === null && !error && <p className="muted subtle-line" role="status">{t('正在读取应用音频…')}</p>}
    {sessions?.length === 0 && <p className="muted subtle-line">{t('当前没有应用在播放声音')}</p>}
    {shown.length > 0 && <ul className="app-mixer-list" aria-label={t('应用音量')}>
      {shown.map((item) => <li key={item.app} className="app-mixer-row" data-active={item.active}>
        <span className="app-mixer-name" title={item.app}>{item.name}</span>
        <IconButton label={item.muted ? t('取消静音 {p1}', { p1: item.name }) : t('静音 {p1}', { p1: item.name })}
          aria-pressed={item.muted} onClick={() => change(item.app, { muted: !item.muted }, true)}>
          {item.muted ? <VolumeX size={16} aria-hidden="true" /> : <Volume2 size={16} aria-hidden="true" />}
        </IconButton>
        <input type="range" min="0" max="100" value={item.percent} aria-label={t('{p1} 音量', { p1: item.name })}
          style={{ '--level': `${item.percent}%` }} onChange={(event) => change(item.app, { percent: Number(event.target.value) })} />
        <output className="numeric">{item.percent}%</output>
      </li>)}
    </ul>}
    {error && <p className="feedback error" role="alert">{t(error)}</p>}
  </div>;
}
