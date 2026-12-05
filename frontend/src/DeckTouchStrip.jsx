import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { AnimatePresence } from 'framer-motion';
import { AudioLines, LoaderCircle, Mic, MicOff, Pause, Play, SkipForward, Sun, Volume2, VolumeX } from 'lucide-react';
import { MediaCover } from './ControlPage.jsx';
import { postJson, request } from './api.js';
import { t } from './i18n/messages.js';
import { IconButton, Modal } from './ui.jsx';
import AppMixer from './AppMixer.jsx';
import { reports } from './controlDevice.js';
import { sendJson } from './api.js';
import { useRefractiveGlass } from './glassEffect.jsx';

const faderInterval = 120;

export function useDeckFaders(target, snapshot, setHostAudio, refreshDevices, reportError) {
  const [optimistic, setOptimistic] = useState(null);
  const queueRef = useRef(null);

  useLayoutEffect(() => {
    setOptimistic(null);
    if (!target) return undefined;
    const controller = new AbortController();
    const queue = { target, controller, pending: {}, writing: false };
    queueRef.current = queue;
    return () => {
      controller.abort();
      clearTimeout(queue.timer);
      clearTimeout(queue.reconcile);
      queueRef.current = null;
    };
  }, [target]);

  useEffect(() => {
    const queue = queueRef.current;
    if (!queue?.reconcile || queue.writing || Object.keys(queue.pending).length) return;
    setOptimistic((previous) => {
      if (previous?.target !== target) return previous;
      return Object.entries(previous.values).every(([key, value]) => snapshot?.[key] === value) ? null : previous;
    });
  }, [snapshot, target]);

  async function flush() {
    const queue = queueRef.current;
    if (!queue || queue.target !== target) return;
    clearTimeout(queue.timer);
    queue.timer = null;
    if (queue.writing || !Object.keys(queue.pending).length) return;
    const change = queue.pending;
    queue.pending = {};
    queue.writing = true;
    const { signal } = queue.controller;
    try {
      const actual = await request(`/api/deck/audio?target=${encodeURIComponent(target)}`, {
        method: 'POST', signal, timeoutMs: 27_000,
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(change),
      });
      if (signal.aborted) return;
      if (target === 'hub') setHostAudio(actual);
      else refreshDevices();
    } catch (error) {
      if (!signal.aborted) {
        reportError(error.message);
        setOptimistic({ target, values: { ...queue.pending } });
        if (target !== 'hub') refreshDevices();
      }
    } finally {
      queue.writing = false;
      if (!signal.aborted) {
        if (Object.keys(queue.pending).length) queue.timer = setTimeout(flush, faderInterval);
        else if (target === 'hub') setOptimistic(null);
        else queue.reconcile = setTimeout(() => setOptimistic(null), 3500);
      }
    }
  }

  function change(field, value, immediate = false) {
    const queue = queueRef.current;
    if (!queue || queue.target !== target) return;
    clearTimeout(queue.reconcile);
    queue.pending[field] = value;
    setOptimistic((previous) => ({ target, values: {
      ...(previous?.target === target ? previous.values : {}), [field]: value,
    } }));
    if (immediate) flush();
    else if (!queue.timer && !queue.writing) queue.timer = setTimeout(flush, faderInterval);
  }

  const values = optimistic?.target === target ? { ...snapshot, ...optimistic.values } : snapshot;
  return { values, change, flush };
}

function Fader({ audio, input = false, updating, disabled, onMixer, Glass }) {
  const volumeField = input ? 'input_percent' : 'percent';
  const muteField = input ? 'input_muted' : 'muted';
  const percent = updating ? null : audio.values?.[volumeField];
  const muted = updating ? null : audio.values?.[muteField];
  const canAdjust = Number.isFinite(percent) && (input || audio.values?.available !== false);
  const canMute = typeof muted === 'boolean' && (input || audio.values?.available !== false);
  const level = canAdjust ? Math.round(percent) : 0;
  const label = t(input ? '麦克风' : '扬声器');
  const muteLabel = input ? t(muted ? '开启麦克风' : '关闭麦克风') : t(muted ? '取消静音' : '静音');
  const Icon = input ? (muted ? MicOff : Mic) : (muted ? VolumeX : Volume2);
  return <div className="deck-strip-module deck-fader" data-updating={updating || undefined} role="group" aria-busy={updating} aria-label={label}>
    {Glass && <Glass className="deck-glass-layer" aria-hidden="true" />}
    <span className="deck-strip-label">{label}
      {updating && <small className="deck-audio-updating"><LoaderCircle size={12} /> {t('更新中')}</small>}
      {onMixer && <button disabled={updating} type="button" className="deck-strip-link" onClick={onMixer}>
        <AudioLines size={13} aria-hidden="true" />{t('应用混音')}</button>}</span>
    <div className="deck-fader-controls">
      <IconButton label={muteLabel} aria-pressed={canMute ? muted : undefined} disabled={disabled || !canMute}
        onClick={() => audio.change(muteField, !muted, true)}><Icon size={16} aria-hidden="true" /></IconButton>
      <input type="range" min="0" max="100" aria-label={label} disabled={disabled || !canAdjust} value={level}
        style={{ '--deck-level': `${level}%` }} onChange={(event) => audio.change(volumeField, Number(event.target.value))}
        onPointerUp={audio.flush} onPointerCancel={audio.flush} onBlur={audio.flush} />
      <output className="numeric">{canAdjust ? `${level}%` : '—'}</output>
    </div>
  </div>;
}

/** Brightness for every display on the target; shown only when the host reports writable brightness. */
function BrightnessFader({ target, disabled, reportError }) {
  const [percent, setPercent] = useState(null);
  const timer = useRef(null);
  const path = `/api/display/brightness?target=${encodeURIComponent(target)}`;
  useEffect(() => {
    const controller = new AbortController();
    request(path, { signal: controller.signal }).then((result) => {
      const levels = (result.displays ?? []).map((item) => item.percent).filter(Number.isFinite);
      setPercent(levels.length ? Math.round(levels.reduce((sum, value) => sum + value, 0) / levels.length) : null);
    }).catch(() => {});
    return () => { controller.abort(); window.clearTimeout(timer.current); };
  }, [path]);
  function change(value) {
    setPercent(value);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => sendJson('POST', path, { display: 'all', percent: value })
      .catch((error) => reportError(error.message)), 180);
  }
  const level = percent ?? 0;
  return <div className="deck-strip-module deck-fader" role="group" aria-label={t('亮度')}>
    <span className="deck-strip-label">{t('亮度')}</span>
    <div className="deck-fader-controls">
      <span className="deck-strip-glyph" aria-hidden="true"><Sun size={16} /></span>
      <input type="range" min="0" max="100" aria-label={t('亮度')} disabled={disabled || percent === null} value={level}
        style={{ '--deck-level': `${level}%` }} onChange={(event) => change(Number(event.target.value))} />
      <output className="numeric">{percent === null ? '—' : `${level}%`}</output>
    </div>
  </div>;
}

export function useDeckAudioGuard(deviceId, target) {
  const [watch, setWatch] = useState(() => ({ deviceId, opened: Date.now(), done: false }));
  if (watch.deviceId !== deviceId) setWatch({ deviceId, opened: Date.now(), done: false });
  const mac = deviceId !== 'hub' && target?.os === 'macos';
  const stamp = Date.parse(target?.snapshot?.volume_checked_at);
  const now = Date.now();
  const idleReading = mac && target.snapshot?.audio_refresh_pending;
  const fresh = mac && !idleReading && target.snapshot?.volume && stamp >= now - 25000;
  const deadline = watch.opened + 3000;
  const updating = mac && !watch.done && !fresh && now < deadline;
  useEffect(() => {
    if (!mac || watch.done) return;
    const finish = () => setWatch(current => current === watch ? { ...watch, done: true } : current);
    if (!updating) { finish(); return; }
    const timer = setTimeout(finish, Math.max(0, deadline - Date.now()));
    return () => clearTimeout(timer);
  }, [watch, mac, updating, deadline]);
  return Boolean(idleReading || updating);
}

export function usesCachedAudio(tile) {
  return tile?.steps?.some(({ action }) => ['mute', 'volume', 'audio_cycle', 'audio_device'].includes(action.id));
}

export default function DeckTouchStrip(props) {
  const updating = useDeckAudioGuard(props.deviceId, props.target);
  return <TouchStrip {...props} updating={updating} />;
}

export function TouchStrip({ deviceId, target, track, faders, onMediaChange, reportError, disabled, updating, visible = true }) {
  const mixerId = useId();
  const Glass = useRefractiveGlass(visible);
  const [mixerOpen, setMixerOpen] = useState(false);
  const brightness = reports(target, 'brightness');
  const mixer = reports(target, 'app_audio');
  const [pending, setPending] = useState(false);
  const playing = track?.status === 'playing';
  const action = track?.actions?.toggle ? 'toggle' : playing ? 'pause' : 'play';
  const PlayIcon = playing ? Pause : Play;
  const activeTrack = track && track.status !== 'stopped';
  const canToggle = activeTrack && (deviceId !== 'hub' || track.actions?.[action]);
  const canSkip = activeTrack && (deviceId !== 'hub' || track.actions?.next);

  async function control(operation) {
    if (disabled || pending) return;
    setPending(true);
    try {
      if (deviceId === 'hub') {
        await postJson('/api/media/action', { action: operation, session_id: track.session_id });
      } else {
        await postJson(`/api/agents/${encodeURIComponent(deviceId)}/command`, {
          action: operation === 'next' ? 'media_next' : 'media_play_pause', payload: {},
        });
      }
    } catch (error) {
      reportError(error.message);
    } finally {
      onMediaChange();
      setPending(false);
    }
  }

  return <div className="deck-touch-strip" role="group" aria-label={t('触控条')} data-modules={brightness ? 4 : 3}>
    <Fader audio={faders} updating={updating} disabled={disabled || updating} onMixer={mixer ? () => setMixerOpen(true) : null} Glass={Glass} />
    <Fader audio={faders} input updating={updating} disabled={disabled || updating} Glass={Glass} />
    {brightness && <BrightnessFader target={deviceId} disabled={disabled} reportError={reportError} />}
    <div className="deck-strip-module deck-strip-media">
      {Glass && <Glass className="deck-glass-layer" aria-hidden="true" />}
      <MediaCover compact track={track} />
      <div className="deck-strip-track">
        <strong title={track?.title}>{activeTrack ? track.title || t('未命名媒体') : t('当前未在播放媒体')}</strong>
        {activeTrack && track.artist && <small title={track.artist}>{track.artist}</small>}
      </div>
      <div className="deck-strip-transport">
        <IconButton label={t(playing ? '暂停' : '播放')} disabled={disabled || !canToggle || pending}
          onClick={() => control(action)}><PlayIcon size={16} aria-hidden="true" /></IconButton>
        <IconButton label={t('下一首')} disabled={disabled || !canSkip || pending}
          onClick={() => control('next')}><SkipForward size={16} aria-hidden="true" /></IconButton>
      </div>
    </div>
    <AnimatePresence>
      {mixerOpen && <Modal key="mixer" id={mixerId} title={t('应用混音')} className="app-mixer-dialog" onClose={() => setMixerOpen(false)}>
        <AppMixer target={deviceId} />
      </Modal>}
    </AnimatePresence>
  </div>;
}
