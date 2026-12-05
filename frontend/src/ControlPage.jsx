import { t } from './i18n/messages.js';
import { memo, Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { AnimatePresence, motion, useIsPresent, useReducedMotion } from 'framer-motion';
import { Maximize2, MessageSquareQuote, Mic, MicOff, Music2, Volume2, VolumeX } from 'lucide-react';
import { postJson, request } from './api.js';
import { IconButton, Modal, ProgressBar } from './ui.jsx';
import { artworkUrl } from './useMedia.js';
import { HardwareSummary, MacQuickControlCard, PowerCard, QuickControlCard } from './HostControls.jsx';
import { DevicePicker, RemoteControl } from './RemoteDevice.jsx';
import Launchers from './Launchers.jsx';
import AppMixer from './AppMixer.jsx';
import { PeripheralsPanel } from './Peripherals.jsx';
import { reports } from './controlDevice.js';
import { SectionBoundary } from './ErrorBoundary.jsx';
import { lazyWithRetry } from './lazyWithRetry.js';
import { useI18n } from './i18n/index.jsx';
import { useRefractiveGlass } from './glassEffect.jsx';
import { usePlayerMotion } from './playerMotion.js';
import { useDeckFaders } from './DeckTouchStrip.jsx';

export const playbackLabels = { get playing() { return t('播放中'); }, get paused() { return t('已暂停'); }, get stopped() { return t('已停止'); }, get offline() { return t('设备离线'); }, get unavailable() { return t('设备状态暂不可用'); } };
const volumePath = '/api/media/volume';
const AmllLyrics = lazyWithRetry(() => import('./AmllLyrics.jsx'), 'AmllLyrics');

export function MediaCover({ track, compact = false, glisseBackdrop }) {
  const [failedVersion, setFailedVersion] = useState(null);
  const available = track?.artwork_version && failedVersion !== track.artwork_version;
  return <span className={`media-cover${compact ? ' media-cover-small' : ''}`} aria-hidden="true">
    {available ? <img key={track.artwork_version} src={artworkUrl(track)} alt="" data-glisse-backdrop={glisseBackdrop}
      onError={() => setFailedVersion(track.artwork_version)} /> : <Music2 data-cover-glyph="" size={compact ? 18 : 35} />}
  </span>;
}

function clockText(seconds) {
  if (!Number.isFinite(seconds)) return '—';
  const whole = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(whole / 60);
  return `${minutes}:${String(whole % 60).padStart(2, '0')}`;
}

function usePosition(track, received) {
  const [now, setNow] = useState(() => performance.now());
  const playing = track?.status === 'playing';
  useEffect(() => {
    if (!playing) return undefined;
    const timer = window.setInterval(() => setNow(performance.now()), 140);
    return () => window.clearInterval(timer);
  }, [playing]);
  if (!track) return 0;
  if (!Number.isFinite(track.position_seconds)) return null;
  const elapsed = playing ? Math.max(0, now - received) / 1000 * (track.playback_rate || 1) : 0;
  return Math.max(0, Math.min(track.duration_seconds ?? Infinity, track.position_seconds + elapsed));
}

function NowGlassControl({ glass, className, children }) {
  const Glass = glass?.Glass;
  return <div className={`now-glass-control ${className}`} onPointerMove={glass?.sampleArtwork}
    onPointerDown={glass?.sampleArtwork} onKeyDown={glass?.sampleArtwork}>
    {Glass && <Glass className="now-glass-layer" aria-hidden="true" data-glisse-refraction={glass.refract ? undefined : 'off'} />}
    {children}
  </div>;
}

function PlaybackProgress({ track, received, compact = false, remaining = false, glass }) {
  const position = usePosition(track, received);
  const duration = track.duration_seconds;
  const progress = duration > 0 && position != null ? position / duration * 100 : null;
  const endTime = remaining && progress != null && Number.isFinite(duration)
    ? `-${clockText(duration - position)}` : clockText(remaining ? null : duration);
  const bar = <ProgressBar value={progress} tone="blue" label={t('播放进度')} />;
  return compact ? <div className="player-card-progress numeric">
    <span>{clockText(position)}</span>{bar}<span>{clockText(duration)}</span>
  </div> : <div className="now-progress">
    <NowGlassControl glass={glass} className="now-glass-progress">{bar}</NowGlassControl>
    <div className="player-times numeric"><span>{clockText(position)}</span><span>{endTime}</span></div>
  </div>;
}

const emptyPlayback = {
  get desktop_unavailable() { return t('等待 Windows 桌面会话'); },
  get media_unavailable() { return t('Windows 媒体会话暂不可用'); },
  get mac_media_unavailable() { return t('macOS 媒体会话暂不可用'); },
};

function MediaUnavailable({ retry }) {
  return <p className="section-empty" role="status">{t('媒体信息暂时不可用')}{' '}
    <button type="button" className="text-link" onClick={retry}>{t('重试')}</button>
  </p>;
}

function PlayerCard({ media, onOpen, onAction }) {
  return <section className="surface panel detail-tile player-card" data-player-card="control" aria-labelledby="player-heading">
    <div className="panel-header"><h2 id="player-heading">{t('正在播放')}</h2></div>
    <PlayerCardSession key={media.track?.session_id} media={media} onAction={onAction} />
    {onOpen && <button className="detail-link" type="button" aria-label={t('展开正在播放')} aria-haspopup="dialog" onClick={onOpen}>
      <Maximize2 size={17} aria-hidden="true" />
    </button>}
  </section>;
}

function PlayerCardSession({ media, onAction }) {
  const { track } = media;
  const [pending, setPending] = useState(false);
  const [commandError, setCommandError] = useState('');
  const playing = track?.status === 'playing';
  const toggleAction = track?.actions?.toggle ? 'toggle' : playing ? 'pause' : 'play';

  async function send(operation) {
    if (pending || !track?.actions?.[operation]) return;
    setPending(true);
    setCommandError('');
    try {
      if (onAction) await onAction(operation);
      else await postJson('/api/media/action', { action: operation, session_id: track.session_id });
    } catch (error) {
      setCommandError(error.message || t('执行失败'));
    } finally {
      media.reload();
      setPending(false);
    }
  }

  return <>
    <div className="player-track"><MediaCover track={track} />
      <div className="player-details">
        {track ? <>
          <h3>{track.title || t('未命名媒体')}</h3>
          {track.artist && <p>{track.artist}</p>}
          <span className="muted media-playback-status">{[track.player, playbackLabels[track.status]].filter(Boolean).join(' · ')}</span>
        </> : media.unavailable || media.stale ? <MediaUnavailable retry={media.reload} />
          : <p className="section-empty">{media.offlineLabel ?? emptyPlayback[media.reason] ?? t('当前未在播放媒体')}</p>}
      </div>
    </div>
    {track?.duration_seconds > 0 && <PlaybackProgress track={track} received={media.received} compact />}
    {track && <div className="player-card-actions" role="group" aria-label={t('快捷播放控制')}>
      <IconButton label={t('上一首')} disabled={pending || !track?.actions?.previous} onClick={() => send('previous')}><PlaybackGlyph kind="previous" /></IconButton>
      <IconButton className="player-card-primary" label={playing ? t('暂停') : t('播放')} disabled={pending || !track?.actions?.[toggleAction]}
        onClick={() => send(toggleAction)}><PlaybackGlyph kind={playing ? 'pause' : 'play'} /></IconButton>
      <IconButton label={t('下一首')} disabled={pending || !track?.actions?.next} onClick={() => send('next')}><PlaybackGlyph kind="next" /></IconButton>
    </div>}
    {commandError && <p className="feedback error" role="alert">{commandError}</p>}
  </>;
}

function useTrackLyrics(track) {
  const [reply, setReply] = useState(null);
  const sessionId = track?.session_id;
  const agentId = track?.agent_id;
  const trackId = track?.track_id;
  const lookupKey = sessionId && trackId && !['offline', 'unavailable'].includes(track.status) && track.title?.trim() && track.artist?.trim()
    ? `${sessionId}:${trackId}` : '';

  useEffect(() => {
    if (!lookupKey) return undefined;
    const controller = new AbortController();
    const params = new URLSearchParams({ track_id: trackId,
      ...(agentId ? { agent_id: agentId } : { session_id: sessionId }) });
    request(`/api/media/lyrics?${params}`, { signal: controller.signal }).then((data) => {
      if (!controller.signal.aborted) setReply({ key: lookupKey, data });
    }).catch(() => {
      if (!controller.signal.aborted) setReply({ key: lookupKey, data: null });
    });
    return () => controller.abort();
  }, [agentId, lookupKey, sessionId, trackId]);

  return reply?.key === lookupKey ? reply.data : null;
}

function LyricsPanel({ lyrics, track, received }) {
  const timeline = useMemo(() => {
    if (lyrics?.status !== 'synced') return [];
    if (lyrics.amll_lines?.length) return lyrics.amll_lines;
    // 部署时也能读取旧接口的逐行响应。
    return (lyrics.lines ?? []).flatMap((line, index, lines) => {
      if (!line.text || !Number.isFinite(line.time)) return [];
      const startTime = Math.round(line.time * 1000);
      const nextTime = Math.round((lines[index + 1]?.time ?? line.time + 4) * 1000);
      const endTime = Math.max(startTime + 1, Math.min(nextTime, startTime + 5000));
      return [{ startTime, endTime, words: [{ startTime, endTime, word: line.text }],
        translatedLyric: '', romanLyric: '', isBG: false, isDuet: false }];
    });
  }, [lyrics]);

  return <section className="now-lyrics" id="now-playing-lyrics" aria-label={t('歌词')}>
    {timeline.length ? <Suspense fallback={<p className="now-lyrics-empty" role="status">{t('正在加载歌词…')}</p>}>
      <AmllLyrics lines={timeline} track={track} received={received} />
    </Suspense> : <p className="lyrics-scroll lyrics-plain" tabIndex={0}>{lyrics.plain}</p>}
  </section>;
}

function mergeVolumeChange(previous, change) {
  const next = { ...previous, ...change };
  for (const prefix of ['', 'input_']) {
    if (change[`${prefix}device_id`] == null) continue;
    delete next[`${prefix}percent`];
    delete next[`${prefix}muted`];
  }
  return next;
}

function useSystemVolume(platform) {
  const [volume, setVolume] = useState(null);
  const [draft, setDraft] = useState(null);
  const [feedback, setFeedback] = useState('');
  const pending = useRef(null);
  const writing = useRef(false);
  const revision = useRef(0);
  const timer = useRef(null);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    let reading = false;
    async function poll() {
      if (reading || writing.current || pending.current || document.hidden) return;
      reading = true;
      const started = revision.current;
      try {
        const actual = await request(volumePath, { signal: controller.signal });
        if (!controller.signal.aborted && started === revision.current) setVolume(actual);
      } catch {
        if (!controller.signal.aborted && started === revision.current) setVolume(null);
      } finally {
        reading = false;
      }
    }
    poll();
    const interval = window.setInterval(poll, 1900);
    document.addEventListener('visibilitychange', poll);
    return () => {
      mounted.current = false;
      controller.abort();
      window.clearInterval(interval);
      window.clearTimeout(timer.current);
      timer.current = null;
      document.removeEventListener('visibilitychange', poll);
    };
  }, []);

  async function flush() {
    window.clearTimeout(timer.current);
    timer.current = null;
    if (!mounted.current || writing.current || !pending.current) return;
    const change = pending.current;
    pending.current = null;
    writing.current = true;
    try {
      const actual = await postJson(volumePath, change);
      if (mounted.current) setVolume(actual);
    } catch (error) {
      if (mounted.current) setFeedback(error.message);
    } finally {
      writing.current = false;
      if (mounted.current && pending.current) timer.current = window.setTimeout(flush, 140);
      else if (mounted.current) setDraft(null);
    }
  }

  function queue(change, immediate = false) {
    revision.current += 1;
    setDraft((previous) => mergeVolumeChange(previous, change));
    setFeedback('');
    pending.current = mergeVolumeChange(pending.current, change);
    if (immediate) flush();
    else if (!timer.current && !writing.current) timer.current = window.setTimeout(flush, 140);
  }

  function channel(prefix, available) {
    const field = (key) => `${prefix}${key}`;
    return { available, percent: draft?.[field('percent')] ?? volume?.[field('percent')] ?? null,
      muted: draft?.[field('muted')] ?? volume?.[field('muted')] ?? false,
      deviceId: draft?.[field('device_id')] ?? volume?.[field('device_id')] ?? '',
      switching: draft?.[field('device_id')] != null, devices: volume?.[field('devices')] ?? [],
      canAdjust: Number.isFinite(volume?.[field('percent')]), canMute: typeof volume?.[field('muted')] === 'boolean',
      queue: (change, immediate) => queue(Object.fromEntries(Object.entries(change).map(([key, value]) => [field(key), value])), immediate),
      flush };
  }
  const hasInput = Boolean(volume?.input_devices?.length || volume?.input_device_id
    || Number.isFinite(volume?.input_percent) || typeof volume?.input_muted === 'boolean');
  return { ...channel('', volume?.available), input: hasInput ? channel('input_', true) : null, feedback,
    unavailableLabel: platform === 'macos' ? t('等待 macOS 音频设备') : undefined };
}

function PlaybackGlyph({ kind }) {
  const shape = {
    play: 'M6 3.7a1 1 0 0 1 1.5-.87l14 8.3a1 1 0 0 1 0 1.74l-14 8.3A1 1 0 0 1 6 20.3z',
    pause: 'M5.5 4h4A1.5 1.5 0 0 1 11 5.5v13A1.5 1.5 0 0 1 9.5 20h-4A1.5 1.5 0 0 1 4 18.5v-13A1.5 1.5 0 0 1 5.5 4ZM14.5 4h4A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-4a1.5 1.5 0 0 1-1.5-1.5v-13A1.5 1.5 0 0 1 14.5 4Z',
    next: 'M1 5a1 1 0 0 1 1.6-.8L12 11V5a1 1 0 0 1 1.6-.8l9 7a1 1 0 0 1 0 1.6l-9 7A1 1 0 0 1 12 19v-6l-9.4 6.8A1 1 0 0 1 1 19z',
    previous: 'M23 5a1 1 0 0 0-1.6-.8L12 11V5a1 1 0 0 0-1.6-.8l-9 7a1 1 0 0 0 0 1.6l9 7A1 1 0 0 0 12 19v-6l9.4 6.8A1 1 0 0 0 23 19z',
    speaker: 'M3 9h3l4-3.6a1 1 0 0 1 1.7.74v11.72a1 1 0 0 1-1.7.74L6 15H3a1 1 0 0 1-1-1v-4a1 1 0 0 1 1-1z',
  };
  const volume = kind === 'volume' || kind === 'volume-low' || kind === 'muted';
  return <svg className={volume ? 'now-volume-glyph' : 'now-playback-glyph'} viewBox="0 0 24 24"
    fill="currentColor" aria-hidden="true" focusable="false">
    <path d={shape[volume ? 'speaker' : kind]} />
    {volume && <path d={kind === 'muted' ? 'm15.5 9 6 6m0-6-6 6'
      : kind === 'volume-low' ? 'M15 9a4 4 0 0 1 0 6' : 'M15 9a4 4 0 0 1 0 6m3-8a7 7 0 0 1 0 10'}
      fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />}
  </svg>;
}

function VolumeControls({ sound, immersive = false, input = false, phoneLandscape = false, glass }) {
  const { available, percent, muted, switching, queue, flush, canAdjust = available, canMute = available } = sound;
  const disabled = !available || switching;
  const muteLabel = input ? (muted ? t('开启麦克风') : t('关闭麦克风')) : (muted ? t('取消静音') : t('静音'));
  const volumeGlyph = muted ? 'muted' : phoneLandscape ? 'volume-low' : 'volume';
  const range = <input className="media-range" type="range" min="0" max="100" aria-label={input ? t('麦克风音量') : t('系统主音量')}
    aria-valuetext={percent == null ? t('音量不可用') : `${percent}%`}
    disabled={disabled || !canAdjust} value={percent ?? 0} style={{ '--range-fill': `${percent ?? 0}%` }}
    onChange={(event) => queue({ percent: Number(event.target.value) })} onPointerUp={flush} onBlur={flush} />;
  return <div className="volume-controls">
    <IconButton label={muteLabel} aria-pressed={canMute ? Boolean(muted) : undefined}
      disabled={disabled || !canMute} onClick={() => queue({ muted: !muted }, true)}>
      {input ? (muted ? <MicOff size={20} /> : <Mic size={20} />)
        : immersive ? <PlaybackGlyph kind={volumeGlyph} /> : muted ? <VolumeX size={21} /> : <Volume2 size={21} />}
    </IconButton>
    {immersive ? <NowGlassControl glass={glass} className="now-glass-volume">{range}</NowGlassControl> : range}
    {phoneLandscape && <PlaybackGlyph kind="volume" />}
    {!immersive && <span className="numeric volume-readout">{percent != null ? `${percent}%` : '—'}</span>}
  </div>;
}

function AudioLayer({ sound, input = false }) {
  const { available, deviceId, switching, devices, queue } = sound;
  const label = input ? t('输入设备') : t('输出设备');
  const hasSelection = devices.some((device) => device.id === deviceId);
  return <div className="audio-layer">
    <label className="volume-device"><span>{label}</span>
      <select value={hasSelection ? deviceId : ''} disabled={!available || switching || !devices.length}
        onChange={(event) => queue({ device_id: event.target.value }, true)}>
        {!hasSelection && <option value="" disabled>{devices.length ? t('选择{p1}', { p1: label }) : available ? t('系统默认') : t('设备暂不可用')}</option>}
        {devices.map((device) => <option key={device.id} value={device.id}>{device.name}</option>)}
      </select>
    </label>
    <VolumeControls sound={sound} input={input} />
  </div>;
}

function VolumeCard({ sound }) {
  const { available, input, feedback, unavailableLabel = t('等待 Windows 音频设备') } = sound;
  return <section className="surface panel volume-card" aria-labelledby="volume-heading">
    <div className="panel-header"><h2 id="volume-heading">{t('系统音量')}</h2></div>
    <AudioLayer sound={sound} />
    {input && <AudioLayer sound={input} input />}
    {!available && !input && <p className="muted subtle-line">{unavailableLabel}</p>}
    {feedback && <p className="feedback error" role="alert">{feedback}</p>}
  </section>;
}

const phoneLandscapeQuery = '(pointer: coarse) and (orientation: landscape) and (max-height: 500px)';

function usePhoneLandscape() {
  const [matches, setMatches] = useState(() => window.matchMedia?.(phoneLandscapeQuery)?.matches ?? false);
  useEffect(() => {
    const query = window.matchMedia?.(phoneLandscapeQuery);
    if (!query) return undefined;
    const update = () => setMatches(query.matches);
    query.addEventListener('change', update);
    update();
    return () => query.removeEventListener('change', update);
  }, []);
  return matches;
}

function PhonePlayerLayer({ className, children }) {
  const present = useIsPresent();
  const reduced = useReducedMotion();
  return <motion.div className={className} inert={!present || undefined} aria-hidden={!present || undefined}
    initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
    transition={{ duration: reduced ? 0 : 0.16 }}>
    {children}
  </motion.div>;
}

export function NowPlaying({ media, sound, lyricsPreferred, onLyrics, onClose, onAction, commandStatus, commandError,
  origin, opener, open = true, onExited }) {
  const { track, sessions } = media;
  const phoneLandscape = usePhoneLandscape();
  const { grab, moving, entered } = usePlayerMotion({ origin, opener, open, onClose, onExited });
  // Lyrics can switch a phone cover from full width to 48px. Let the artwork
  // hand off at its measured destination before loading a different layout.
  const foundLyrics = useTrackLyrics(origin === 'control' && !entered ? null : track);
  const lyrics = Number.isFinite(track?.position_seconds) ? foundLyrics : { plain: foundLyrics?.plain };
  const hasLyrics = Boolean(lyrics?.amll_lines?.length || lyrics?.lines?.some((line) => line.text) || lyrics?.plain?.trim());
  const showLyrics = lyricsPreferred && hasLyrics;
  const present = useIsPresent();
  const Glass = useRefractiveGlass(present && !moving && open && !(phoneLandscape && showLyrics));
  const [interacting, setInteracting] = useState(false);
  const glassIdleTimer = useRef(null);
  const glisseBackdrop = Glass ? '' : undefined;
  const glass = { Glass, refract: !track?.artwork_version || interacting, sampleArtwork: Glass ? sampleArtwork : undefined };
  const [pending, setPending] = useState(false);
  const [feedback, setFeedback] = useState('');
  const playing = track?.status === 'playing';
  const action = track?.actions?.toggle ? 'toggle' : playing ? 'pause' : 'play';

  useEffect(() => {
    if (!Glass) setInteracting(false);
    return () => window.clearTimeout(glassIdleTimer.current);
  }, [Glass]);

  function sampleArtwork() {
    if (!Glass || !track?.artwork_version || document.hidden) return;
    // Marked backdrops keep Glisse's frame loop running until refraction is turned off.
    window.clearTimeout(glassIdleTimer.current);
    setInteracting(true);
    glassIdleTimer.current = window.setTimeout(() => setInteracting(false), 240);
  }

  async function send(operation) {
    if (pending || !track?.actions?.[operation]) return;
    setPending(true);
    setFeedback('');
    try {
      if (onAction) await onAction(operation);
      else await postJson('/api/media/action', { action: operation, session_id: track.session_id });
    } catch (error) {
      setFeedback(error.message);
    } finally {
      media.reload();
      setPending(false);
    }
  }

  const sessionSelector = sessions.length > 1 && <select className="now-session" aria-label={t('切换播放器')}
    value={track?.session_id ?? ''} disabled={pending} onChange={(event) => {
      setFeedback('');
      media.select(event.target.value);
    }}>
    {sessions.map((item, index) => <option key={item.session_id} value={item.session_id}>
      {sessions.some((other) => other.session_id !== item.session_id && other.player === item.player)
        ? `${item.player} ${index + 1}` : item.player}
    </option>)}
  </select>;

  const trackDetails = <div className="now-track">
    {!track && (media.unavailable || media.stale) ? <MediaUnavailable retry={media.reload} />
      : <h3>{track ? track.title || t('未命名媒体') : emptyPlayback[media.reason] ?? t('当前未在播放媒体')}</h3>}
    {track?.artist && <p>{track.artist}</p>}
    {phoneLandscape ? sessionSelector : track?.album && <p className="muted">{track.album}</p>}
  </div>;
  const playbackControls = <>
    {track && <PlaybackProgress track={track} received={media.received} remaining={phoneLandscape} glass={glass} />}
    <div className="now-transport">
      {track && <div className="player-actions">
        <NowGlassControl glass={glass} className="now-glass-button">
          <IconButton label={t('上一首')} disabled={pending || !track?.actions?.previous} onClick={() => send('previous')}><PlaybackGlyph kind="previous" /></IconButton>
        </NowGlassControl>
        <NowGlassControl glass={glass} className="now-glass-button">
          <IconButton className="player-primary" label={playing ? t('暂停') : t('播放')} disabled={pending || !track?.actions?.[action]}
            onClick={() => send(action)}><PlaybackGlyph kind={playing ? 'pause' : 'play'} /></IconButton>
        </NowGlassControl>
        <NowGlassControl glass={glass} className="now-glass-button">
          <IconButton label={t('下一首')} disabled={pending || !track?.actions?.next} onClick={() => send('next')}><PlaybackGlyph kind="next" /></IconButton>
        </NowGlassControl>
      </div>}
      <VolumeControls sound={sound} immersive phoneLandscape={phoneLandscape} glass={glass} />
    </div>
  </>;
  const lyricsPanel = showLyrics && <SectionBoundary key={`${track.session_id}:${track.track_id}`} onBack={() => onLyrics(false)}>
    <LyricsPanel lyrics={lyrics} track={track} received={media.received} />
  </SectionBoundary>;
  const lyricsLabel = phoneLandscape ? (showLyrics ? t('隐藏歌词') : t('显示歌词')) : t('歌词');
  const lyricsHint = phoneLandscape && !hasLyrics ? t('暂无歌词') : undefined;
  const phoneLyricsControl = {
    'aria-pressed': Boolean(showLyrics), 'aria-controls': 'now-phone-lyrics', 'aria-description': lyricsHint,
    disabled: !hasLyrics, onClick: () => { if (hasLyrics) onLyrics(!showLyrics); },
  };

  const playbackError = feedback || sound.feedback || commandError;
  return <Modal id="now-playing" title={t('正在播放')} onClose={onClose}
    className={`now-playing-dialog${phoneLandscape ? ' now-phone-landscape' : ''}`}
    headerActions={<>{!phoneLandscape && sessionSelector}<button ref={grab} type="button"
      className="button icon-button modal-close now-grab" aria-label={t('关闭播放器')} onClick={onClose} /></>}>
    <div className="now-backdrop-home" aria-hidden="true" />
    <div className="now-backdrop" aria-hidden="true">
      {track?.artwork_version && <div className="now-ambient-art" style={{ backgroundImage: `url("${artworkUrl(track)}")` }}>
        <div className="now-sharp-art" />
        <div className="now-ambient" data-glisse-backdrop={glisseBackdrop} style={{ backgroundImage: 'inherit' }} />
      </div>}
    </div>
    {phoneLandscape ? <div className="now-stage now-phone-stage">
      <button type="button" className="now-phone-cover" aria-label={lyricsLabel} title={lyricsHint || lyricsLabel} {...phoneLyricsControl}>
        <MediaCover track={track} glisseBackdrop={glisseBackdrop} />
      </button>
      <div className="now-phone-player">
        <div className="now-phone-heading">
          {trackDetails}
          <IconButton className="now-lyrics-toggle" label={lyricsLabel} title={lyricsHint || lyricsLabel} {...phoneLyricsControl}>
            <MessageSquareQuote size={23} aria-hidden="true" />
          </IconButton>
        </div>
        <div className="now-phone-modes">
          <AnimatePresence initial={false}>
            {!showLyrics && <PhonePlayerLayer key="controls" className="now-phone-controls">{playbackControls}</PhonePlayerLayer>}
          </AnimatePresence>
          <div className="now-lyrics-slot" id="now-phone-lyrics">
            <AnimatePresence initial={false}>
              {showLyrics && <PhonePlayerLayer key="lyrics" className="now-phone-lyrics">{lyricsPanel}</PhonePlayerLayer>}
            </AnimatePresence>
          </div>
        </div>
      </div>
    </div> : <>
      <div className="now-stage" data-lyrics={showLyrics}>
        <div className="now-player">
          <div className="now-identity">
            <MediaCover track={track} glisseBackdrop={glisseBackdrop} />
            {trackDetails}
          </div>
          {playbackControls}
        </div>
        <div className="now-lyrics-slot">{lyricsPanel}</div>
      </div>
      <div className="now-footer">
        {hasLyrics && <IconButton className="now-lyrics-toggle" label={lyricsLabel} aria-pressed={showLyrics}
          aria-controls={showLyrics ? 'now-playing-lyrics' : undefined} onClick={() => onLyrics(!showLyrics)}>
          <MessageSquareQuote size={23} />
        </IconButton>}
      </div>
    </>}
    <p className={`now-command-feedback ${playbackError ? 'now-feedback' : 'muted'}`}
      aria-live="polite" aria-atomic="true">{playbackError || commandStatus}</p>
  </Modal>;
}

// The card owns the live command/volume controller. The App-level dialog subscribes
// independently so it can finish closing even if navigation removes the card.
function playbackSource() {
  let playback;
  const listeners = new Set();
  return {
    read: () => playback,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    publish(next) { playback = next; listeners.forEach(listener => listener()); },
  };
}

function PlaybackControls({ open, onOpenPlayer, ...playback }) {
  const { media, sound, onAction, commandError, commandStatus } = playback;
  const [source] = useState(playbackSource);
  useLayoutEffect(() => { source.publish(playback); });
  return <>
    <div className="media-control-grid">
      <PlayerCard media={media} onOpen={event => onOpenPlayer(event.currentTarget, source)} onAction={onAction} />
      <VolumeCard sound={sound} />
    </div>
    {!open && (commandError ? <p className="feedback error" role="alert">{commandError}</p>
      : commandStatus && <p className="feedback muted" role="status">{commandStatus}</p>)}
  </>;
}

function ControlPlayer({ source, ...props }) {
  const playback = useSyncExternalStore(source.subscribe, source.read);
  return <NowPlaying {...playback} {...props} />;
}

function TodayHostPlayer({ platform, ...props }) {
  const sound = useSystemVolume(platform);
  return <NowPlaying {...props} sound={sound} />;
}

function TodayAgentPlayer({ device, deviceId, reload, commandsReadAt, ...props }) {
  const [feedback, setFeedback] = useState('');
  const [lastCommand, setLastCommand] = useState(null);
  const [toggle, setToggle] = useState(null);
  const [lastToggle, setLastToggle] = useState(null);
  const snapshot = device?.snapshot;
  const available = Boolean(device?.online && !device.statusUnknown);
  const faders = useDeckFaders(available ? deviceId : null, snapshot?.volume, undefined, reload, setFeedback);
  const sound = { ...faders.values, available: available && Boolean(faders.values), feedback,
    canAdjust: Number.isFinite(faders.values?.percent), canMute: typeof faders.values?.muted === 'boolean',
    queue: (change, immediate) => Object.entries(change).forEach(([key, value]) => faders.change(key, value, immediate)),
    flush: faders.flush };
  const received = useMemo(() => {
    const age = Math.max(0, Date.now() - Date.parse(device?.last_seen)) || 0;
    const mediaDelay = Math.max(0, Date.parse(snapshot?.timestamp) - Date.parse(snapshot?.media?.updated_at)) || 0;
    return performance.now() - Math.min(15000, age + mediaDelay);
  }, [device?.last_seen, snapshot?.timestamp, snapshot?.media?.updated_at]);
  const commands = device?.commands;
  const receiptFor = id => commands?.find(command => command.id === id);
  const receipt = receiptFor(lastCommand?.id) ?? lastCommand;
  const lastToggleId = lastToggle?.id;
  // A list requested before enqueue acknowledgement can legitimately omit this ID.
  const toggleReceipt = receiptFor(lastToggleId) ?? (commandsReadAt > lastToggle?.acknowledgedAt ? null : lastToggle);
  const failed = command => command?.status === 'failed' || command?.status === 'expired';
  const pending = command => command?.status === 'queued' || command?.status === 'delivered';
  const media = snapshot?.media;
  // A heartbeat after command success can still contain cached media.
  const awaitingToggle = toggle && available && !failed(toggleReceipt)
    && (!media || (media.track_id === toggle.trackId && media.status !== toggle.status));
  useEffect(() => {
    if (!toggle) return;
    if (!awaitingToggle) {
      setToggle(null);
      return;
    }
    const timer = window.setTimeout(() => setToggle(null), 8000);
    return () => window.clearTimeout(timer);
  }, [toggle, awaitingToggle]);
  const toggleBlocked = awaitingToggle || pending(toggleReceipt) || commands?.some(command => command.id !== lastToggleId
    && command.action === 'media_play_pause' && (pending(command) || (command.status === 'succeeded'
      && command.completed_at && Date.parse(device.last_seen) <= Date.parse(command.completed_at))));
  const predicted = awaitingToggle && toggle.trackId === media?.track_id ? toggle : null;
  const track = media && { ...media, agent_id: deviceId, session_id: deviceId,
    status: available ? predicted?.status ?? media.status : device?.statusUnknown ? 'unavailable' : 'offline',
    position_seconds: predicted?.position ?? media.position_seconds,
    actions: { previous: available, toggle: available && !toggleBlocked, next: available } };
  async function onAction(operation) {
    const action = { previous: 'media_previous', next: 'media_next', toggle: 'media_play_pause' }[operation];
    if (!track?.actions[operation] || !action) return;
    const toggling = operation === 'toggle';
    if (toggling) {
      setLastToggle(null);
      const now = performance.now();
      const playing = track.status === 'playing';
      const elapsed = playing ? Math.max(0, (now - received) / 1000) : 0;
      setToggle({ trackId: track.track_id, status: playing ? 'paused' : 'playing', received: now,
        position: Number.isFinite(track.position_seconds) ? Math.min(track.duration_seconds ?? Infinity, track.position_seconds + elapsed) : null });
    }
    setLastCommand(null);
    try {
      const queued = await postJson(`/api/agents/${encodeURIComponent(deviceId)}/command`, { action, payload: {} });
      setLastCommand({ ...queued, action });
      if (toggling) setLastToggle({ ...queued, acknowledgedAt: performance.now() });
    } catch (error) {
      if (toggling) setToggle(null);
      throw error;
    }
  }
  const failure = toggle && failed(toggleReceipt) ? toggleReceipt : failed(receipt) ? receipt : null;
  const commandError = failure && [t(failure.status === 'expired' ? '等待超时' : '执行失败'),
    failure.status === 'failed' && t(failure.message)].filter(Boolean).join(' · ');
  return <NowPlaying {...props} media={{ track, sessions: [], received: predicted?.received ?? received, reload }}
    sound={sound} onAction={onAction} commandError={commandError} />;
}

export function PlayerOverlay({ player, device, media, platform, reload, ...props }) {
  const shared = { ...props, origin: player.origin, opener: player.opener };
  if (player.playback) return <ControlPlayer {...shared} source={player.playback} />;
  if (player.deviceId) return <TodayAgentPlayer {...shared} device={device} deviceId={player.deviceId} reload={reload} />;
  return <TodayHostPlayer {...shared} media={media} platform={platform} />;
}

function HostControl({ sample, platform, power, onMonitor, media, ...player }) {
  const sound = useSystemVolume(platform);
  const reason = platform === 'macos' && emptyPlayback[media.reason] ? 'mac_media_unavailable' : media.reason;
  return <>
    <HardwareSummary sample={sample} platform={platform} power={power.data} onOpen={onMonitor} />
    {platform === 'macos' && <MacQuickControlCard />}
    {platform === 'windows' && <div className="host-control-grid">
      <PowerCard controller={power} />
      <QuickControlCard />
    </div>}
    <Launchers />
    <PlaybackControls sound={sound} media={{ ...media, reason }} {...player} />
  </>;
}

function ControlPage({ hub, devices, device, loadingDevices, offlineNotice, onDevice, onAgentCommand, onAgentActivity, ...props }) {
  useI18n();
  return <>
    <div className="page-heading control-heading"><h1>{t('控制')}</h1>
      <DevicePicker id="control-device" hub={hub} devices={devices} device={device} onChange={onDevice} />
    </div>
    {offlineNotice && <p className="feedback" role="status">{offlineNotice}</p>}
    {device?.statusUnknown && <p className="feedback" role="status">{loadingDevices ? t('正在读取设备…') :
      t('暂时无法确认 {p1} 的状态，设备操作已暂停。', { p1: device.name })}</p>}
    {device?.snapshot && <RemoteControl key={device.device_id} device={device} onMonitor={props.onMonitor}
      onCommand={onAgentCommand} onActivity={onAgentActivity}>
      {(playback) => <PlaybackControls {...playback} open={props.open} onOpenPlayer={props.onOpenPlayer} />}
    </RemoteControl>}
    {!device && <HostControl platform={hub.platform} {...props} />}
    {!device && reports(hub, 'app_audio') && <AppMixer target="hub" panel />}
    {/* Distinct key prefix: sharing RemoteControl's key duplicated sibling keys and stacked stale copies. */}
    <PeripheralsPanel key={`peripherals:${device?.device_id ?? 'hub'}`} target={device ?? hub} />
  </>;
}

export default memo(ControlPage);
