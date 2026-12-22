import { useState } from 'react';
import { TaskReadout } from './DeckAiTasks.jsx';
import { Plus } from 'lucide-react';
import { CUSTOM_ICON_RE, DECK_ICONS, PRESET_ICONS } from './deckIcons.js';
import { appIconUrl, APP_ICON_RE } from './deckApps.jsx';
import { httpUrl } from './api.js';
import { getLocale, t } from './i18n/messages.js';
import { focusClock } from './useFocusTimer.js';
import { bytes, peripheralSleepLabel, rate } from './format.js';

export const liveLabels = { cpu: 'CPU 负载与温度', gpu: 'GPU 负载与温度', memory: '内存', network: '网络', system: '系统概览',
  peripherals: '外设电量', focus: '专注计时', ai: 'AI 额度', ai_tasks: 'AI 任务' };
const liveTitles = { cpu: 'CPU', gpu: 'GPU', memory: '内存', network: '网络', system: '系统概览', peripherals: '外设电量',
  focus: '专注计时', ai: 'AI 额度', ai_tasks: 'AI 任务' };
/** 「截图」 already means Screen Peek in the UI, so the keystroke screenshot preset gets its own name. */
export const presetLabels = { region_screenshot: '区域截图' };
const folderNames = { desktop: '桌面', downloads: '下载文件夹', documents: '文稿', pictures: '图片', music: '音乐', videos: '视频', home: '个人文件夹' };
const peripheralIcons = { mouse: 'mouse', keyboard: 'keyboard', headset: 'headphones', earbuds: 'headphones', controller: 'gamepad' };

/* Glyphs that older layouts (and the default layout) stored as text. They are
 * placeholders, not user choices, so the key derives a proper icon from its action. */
const LEGACY_GLYPHS = new Set(['🔈', '🔇', '🔊', '⏱', '⏱️', '⏹', '📷', '🌡', '🌡️', '✦', '✨', '▦', '📁', '▣', '◉',
  '←', '→', '⏮', '⏯', '⏭', '−', '+', '-']);

export function pluginLabel(names, fallback) {
  return names?.[getLocale()] ?? names?.[getLocale().slice(0, 2)] ?? names?.['en-US'] ?? names?.en ?? t(fallback);
}

function hostname(url) {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return ''; }
}

export function labelFor(tile, layout, catalog) {
  if (tile.title) return tile.title;
  if (tile.page) return t(layout.scenes.find((scene) => scene.id === tile.page)?.title ?? '文件夹');
  if (tile.live) return t(liveTitles[tile.live] ?? '实时信息键');
  if (tile.feedback && !tile.steps.length) {
    const { plugin_id, feedback_id, variable_id } = tile.feedback;
    const plugin = catalog?.plugins.find((item) => item.id === plugin_id);
    const spec = variable_id ? plugin?.variables.find((item) => item.id === variable_id)
      : plugin?.feedbacks.find((item) => item.id === feedback_id);
    return pluginLabel(spec?.name, '插件状态');
  }
  if (tile.steps.length > 1) return t('多动作');
  const action = tile.steps[0]?.action;
  if (action?.id === 'plugin') {
    const plugin = catalog?.plugins.find((item) => item.id === action.params.plugin_id);
    return pluginLabel(plugin?.actions.find((item) => item.id === action.params.action_id)?.name, '插件动作');
  }
  if (action?.id === 'preset') {
    if (presetLabels[action.params.preset]) return t(presetLabels[action.params.preset]);
    const labels = catalog?.actions.find((item) => item.id === 'preset')?.parameters[0]?.options;
    return t(labels?.find((item) => item.value === action.params.preset)?.label ?? '桌面预设');
  }
  if (action?.id === 'open_url') return hostname(action.params.url) || t('打开网址');
  if (action?.id === 'launcher') return catalog?.launchers.find((item) => item.id === action.params.id)?.name ?? t('快捷启动');
  if (action?.id === 'open_folder') {
    const folder = String(action.params.folder ?? '');
    return folder.startsWith('custom:') ? catalog?.folders?.find((item) => `custom:${item.id}` === folder)?.name ?? t('文件夹')
      : t(folderNames[folder] ?? '文件夹');
  }
  if (action?.id === 'app_volume') return `${appName(action.params.app)} ${action.params.step < 0 ? '−' : '+'}`;
  if (action?.id === 'app_mute') return appName(action.params.app);
  if (action?.id === 'appearance' && action.params.mode !== 'toggle') return t(action.params.mode === 'dark' ? '深色' : '浅色');
  if (action?.id === 'media') return t(({ toggle: '播放 / 暂停', next: '下一首', previous: '上一首' })[action.params.action]);
  if (action?.id === 'volume') return t(action.params.step < 0 ? '音量 −' : '音量 +');
  if (action?.id === 'mute') return t(action.params.direction === 'input' ? '麦克风静音' : '静音');
  if (action?.id === 'desktop') return t(action.params.action === 'lock' ? '锁屏' : '关闭显示器');
  if (action?.id === 'screenshot') return t('看一眼屏幕');
  return t(catalog?.actions.find((item) => item.id === action?.id)?.name ?? '动作');
}

/** "spotify.exe" → "Spotify" for audio-session keys without a title. */
function appName(app) {
  const base = String(app ?? '').replace(/\.exe$/i, '');
  return base ? base.charAt(0).toUpperCase() + base.slice(1) : t('应用');
}

function autoIcon(tile, state) {
  if (tile.kind === 'folder') return 'folder-open';
  if (tile.kind === 'live') return ({ cpu: 'cpu', gpu: 'gpu', memory: 'memory', network: 'arrow-down-up', system: 'system',
    focus: 'timer', ai: 'sparkles', ai_tasks: 'bot', peripherals: peripheralIcons[state.readings?.kind] ?? 'battery' })[tile.live] ?? 'gauge';
  if (tile.steps?.length > 1) return 'layers';
  const action = tile.steps?.[0]?.action;
  const params = action?.params ?? {};
  switch (action?.id) {
    case 'mute': return params.direction === 'input' ? state.active ? 'mic-off' : 'mic' : state.active ? 'volume-x' : 'volume-2';
    case 'volume': return params.step < 0 ? 'volume-down' : 'volume-up';
    case 'media': return params.action === 'next' ? 'skip-forward' : params.action === 'previous' ? 'skip-back'
      : state.active ? 'pause' : 'play';
    case 'screenshot': return 'screen-peek';
    case 'focus': return 'timer';
    case 'desktop': return params.action === 'lock' ? 'lock' : 'display-off';
    case 'preset': return PRESET_ICONS[params.preset] ?? 'keyboard';
    case 'hotkey': case 'text': return 'keyboard';
    case 'webhook': return 'globe';
    case 'open_url': return 'open-url';
    case 'launcher': return 'launch-app';
    case 'power': return 'gauge';
    case 'audio_device': case 'audio_cycle': return 'audio-output';
    case 'keep_awake': return 'coffee';
    case 'clipboard': return 'clipboard';
    case 'app': return 'launch-app';
    case 'brightness': return 'sun';
    case 'appearance': return params.mode === 'light' ? 'sun' : params.mode === 'dark' ? 'moon' : 'sun-moon';
    case 'dnd': return 'bell-off';
    case 'app_volume': return params.step < 0 ? 'volume-down' : 'volume-up';
    case 'app_mute': return 'volume-x';
    case 'window_topmost': return 'pin';
    case 'open_folder': return 'folder-open';
    case 'plugin': return 'plug';
    default: return 'zap';
  }
}

export function KeyIcon({ tile, state, deviceId, appIcons }) {
  const [failedUrl, setFailedUrl] = useState(null);
  if (!tile) return <span className="deck-key-empty-plus"><Plus strokeWidth={1.8} /></span>;
  if (APP_ICON_RE.test(tile.icon ?? '') && deviceId && (!appIcons || appIcons.iconStatus === 'ready')) {
    const url = appIconUrl(deviceId, tile.icon.slice(4), appIcons?.revision);
    if (url !== failedUrl) return <span className="deck-key-glyph deck-key-app" aria-hidden="true">
      <img src={url} alt="" decoding="async" draggable={false} onError={() => {
        setFailedUrl(url);
        appIcons?.checkIconRevision?.();
      }} /></span>;
  }
  if (CUSTOM_ICON_RE.test(tile.icon)) {
    return <img className="deck-key-cover" src={httpUrl(tile.icon).href} alt="" decoding="async" draggable={false} />;
  }
  const custom = tile.icon?.trim();
  if (custom && !custom.startsWith('lucide:') && !APP_ICON_RE.test(custom) && !LEGACY_GLYPHS.has(custom)) {
    return <span className="deck-key-glyph deck-key-emoji" aria-hidden="true">{custom}</span>;
  }
  const chosen = custom?.startsWith('lucide:') ? custom.slice(7) : null;
  const key = APP_ICON_RE.test(custom ?? '') ? 'launch-app' : chosen && Object.hasOwn(DECK_ICONS, chosen) ? chosen : autoIcon(tile, state);
  const Icon = DECK_ICONS[key] ?? DECK_ICONS.zap;
  return <span className="deck-key-glyph" aria-hidden="true"><Icon strokeWidth={2.1} /></span>;
}

const finite = (value) => (Number.isFinite(value) ? value : null);
const clamp = (value) => (value == null ? null : Math.max(0, Math.min(100, value)));
const thermal = (temperature) => temperature == null ? null : temperature >= 85 ? 'hot' : temperature >= 70 ? 'warm' : 'cool';
const reserve = (percent) => percent == null ? null : percent <= 15 ? 'hot' : percent <= 35 ? 'warm' : 'cool';
/** Peripheral battery: red below 15 %, amber below 25 %. */
export const batteryTone = (percent) => percent == null ? null : percent < 15 ? 'hot' : percent < 25 ? 'warm' : 'cool';
const partNames = { left: '左', right: '右', case: '盒' };

function lowestPeripheral(devices) {
  return [...(devices ?? [])].filter((device) => Number.isFinite(peripheralLevel(device)))
    .sort((a, b) => peripheralLevel(a) - peripheralLevel(b))[0] ?? null;
}

/** A device's level: its own battery, or the lowest of its parts (AirPods L/R). */
export function peripheralLevel(device) {
  if (Number.isFinite(device?.battery)) return device.battery;
  const parts = Object.entries(device?.parts ?? {}).filter(([key]) => key !== 'case').map(([, part]) => part?.battery);
  const levels = parts.filter(Number.isFinite);
  return levels.length ? Math.min(...levels) : null;
}

export function partsText(device) {
  return ['left', 'right', 'case'].filter((key) => Number.isFinite(device?.parts?.[key]?.battery))
    .map((key) => `${t(partNames[key])} ${device.parts[key].battery}%`).join(' · ');
}

function memoryPercent(memory) {
  if (!memory) return null;
  if (Number.isFinite(memory.percent)) return memory.percent;
  return memory.total_bytes > 0 && Number.isFinite(memory.used_bytes) ? memory.used_bytes / memory.total_bytes * 100 : null;
}

/** Normalized readings for a live key; every field may be null while data is loading or unsupported. */
export function liveReadings(kind, { sample, focus, ai, peripherals, source }) {
  if (kind === 'focus') return { value: focusClock(focus.remaining), active: focus.running };
  if (kind === 'ai') {
    const provider = aiReading(ai, source);
    const percent = clamp(finite(provider?.percent));
    return { load: percent, tone: reserve(percent), name: provider?.name ?? null, tokens: provider?.tokens ?? null,
      hint: provider?.window ? t(provider.window === 'seven_day' ? '7 天窗口' : '5 小时窗口')
        : provider?.tokens != null ? t('今日 {p1}', { p1: compactTokens(provider.tokens) }) : null };
  }
  if (kind === 'memory') {
    const memory = sample?.memory;
    const used = finite(memory?.used_bytes);
    const total = finite(memory?.total_bytes);
    return { load: clamp(finite(memoryPercent(memory))), hint: used != null && total ? `${bytes(used)} / ${bytes(total)}` : null };
  }
  if (kind === 'network') {
    return { down: finite(sample?.network?.download_bytes_per_sec), up: finite(sample?.network?.upload_bytes_per_sec) };
  }
  if (kind === 'peripherals') {
    const device = !source || source === 'lowest' ? lowestPeripheral(peripherals)
      : peripherals?.find((item) => item.id === source) ?? null;
    const level = clamp(finite(peripheralLevel(device)));
    return { load: level, tone: device?.asleep ? null : batteryTone(level), name: device?.name ?? null, kind: device?.kind ?? null,
      asleep: device?.asleep, charging: !device?.asleep && device?.charging === true,
      hint: device?.asleep ? peripheralSleepLabel(device.updated_at) : device?.parts ? partsText(device) : device ? null : t('无外设') };
  }
  if (kind === 'cpu' || kind === 'gpu') {
    const source = kind === 'cpu' ? sample?.cpu : sample?.gpus?.[0];
    const temperature = finite(source?.temperature_c);
    return { load: clamp(finite(source?.usage_percent)), temperature, tone: thermal(temperature) };
  }
  if (kind === 'system') {
    return {
      cpu: clamp(finite(sample?.cpu?.usage_percent)),
      gpu: clamp(finite(sample?.gpus?.[0]?.usage_percent)),
      memory: clamp(finite(memoryPercent(sample?.memory))),
      down: finite(sample?.network?.download_bytes_per_sec),
      up: finite(sample?.network?.upload_bytes_per_sec),
      tone: thermal(finite(sample?.cpu?.temperature_c)),
    };
  }
  return {};
}

const pct = (value) => (value == null ? '—' : Math.round(value));
const tokenFormat = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 });
const compactTokens = (value) => `${tokenFormat.format(value)} tokens`;

/** Quota for one /api/ai/usage source; 'auto' prefers the first source with a quota, then today's tokens. */
export function aiReading(ai, source = 'auto') {
  const sources = ai?.sources?.filter((item) => item.available !== false) ?? [];
  const read = (item) => {
    if (!item) return null;
    const window = ['five_hour', 'seven_day'].find((key) => Number.isFinite(item.quota?.[key]?.remaining_percent));
    const today = item.today_tokens;
    return { name: item.name, window, percent: window ? item.quota[window].remaining_percent : null,
      tokens: Number.isFinite(today) ? today : null };
  };
  if (source && source !== 'auto') return read(sources.find((item) => item.id === source));
  return read(sources.find((item) => item.quota && read(item)?.window)) ?? read(sources.find((item) => item.id === 'codex'));
}

function Meter({ value, tone }) {
  return <span className="deck-meter" data-tone={tone ?? undefined} aria-hidden="true">
    <span style={{ '--meter': `${value ?? 0}%` }} />
  </span>;
}

function SystemCell({ label, value, unit, bar }) {
  return <span className="deck-sys-cell">
    <span className="deck-sys-label">{label}</span>
    <strong className="deck-sys-value numeric">{value}{unit && <small>{unit}</small>}</strong>
    {bar !== undefined && <Meter value={bar} />}
  </span>;
}

/** Rich instrument face for CPU, GPU, AI quota and the System Overview key. */
export function LiveReadout({ tile, title, readings, preview, hidden }) {
  const Icon = DECK_ICONS[autoIcon(tile, { readings })] ?? DECK_ICONS.gauge;
  const head = <span className="deck-live-head">
    <span className="deck-live-icon" aria-hidden="true"><Icon strokeWidth={2.2} /></span>
    <span className="deck-live-title">{readings.name ?? title}</span>
    {readings.temperature != null && <span className="deck-live-chip numeric" data-tone={readings.tone}>{Math.round(readings.temperature)}°C</span>}
    {readings.badge && <span className="deck-live-chip deck-live-badge">{readings.badge}</span>}
    {readings.charging && <span className="deck-live-chip" data-tone="cool" aria-label={t('充电中')}>⚡</span>}
  </span>;
  if (tile.live === 'ai_tasks') return <TaskReadout head={head} preview={preview} hidden={hidden} />;
  if (tile.live === 'network') {
    const down = rate(readings.down);
    const up = rate(readings.up);
    return <span className="deck-live" data-live="network">
      {head}
      <strong className="deck-live-value numeric">↓ {down.value}<small>{down.unit}</small></strong>
      <span className="deck-live-hint numeric">↑ {up.value} {up.unit}</span>
    </span>;
  }
  if (tile.live === 'system') {
    const down = rate(readings.down);
    return <span className="deck-live" data-live="system">
      {head}
      <span className="deck-sys-grid">
        <SystemCell label="CPU" value={pct(readings.cpu)} unit={readings.cpu == null ? '' : '%'} bar={readings.cpu} />
        <SystemCell label="GPU" value={pct(readings.gpu)} unit={readings.gpu == null ? '' : '%'} bar={readings.gpu} />
        <SystemCell label={t('内存')} value={pct(readings.memory)} unit={readings.memory == null ? '' : '%'} bar={readings.memory} />
        <SystemCell label={t('网络 ↓')} value={down.value} unit={down.unit} />
      </span>
    </span>;
  }
  return <span className="deck-live" data-live={tile.live} data-asleep={readings.asleep || undefined}>
    {head}
    <strong className="deck-live-value numeric">{pct(readings.load)}{readings.load != null && <small>%</small>}</strong>
    {!readings.asleep && <Meter value={readings.load} tone={readings.tone} />}
    {readings.hint && <span className="deck-live-hint numeric" title={readings.hint}>{readings.hint}</span>}
  </span>;
}

/** Live keys that get the instrument face instead of a big value. */
export const RICH_LIVE = new Set(['cpu', 'gpu', 'ai', 'ai_tasks', 'system', 'memory', 'network', 'peripherals']);

export function tileState(tile, { sample, audio, media, focus, ai, feedback, peripherals, system }) {
  if (!tile) return {};
  if (focus?.unsynced && (tile.live === 'focus' || tile.steps.some(step => step.action.id === 'focus'))) return { disabled: true, warning: t('未同步'), value: `${focusClock(focus.remaining)} · ${t('未同步')}` };
  const params = tile.steps[0]?.action.params;
  const action = tile.steps[0]?.action.id;
  if (tile.feedback) {
    if (feedback?.error === 'plugin_unavailable') return { warning: t('插件不可用') };
    if (feedback?.error === 'plugin_error') return { warning: t('插件出错') };
    const scalar = typeof feedback === 'object' && feedback !== null ? feedback.value ?? feedback.active : feedback;
    const active = typeof feedback === 'object' && feedback !== null ? feedback.active ?? scalar === true : scalar === true;
    return { value: typeof scalar === 'boolean' ? t(scalar ? '开启' : '关闭') :
      typeof scalar === 'string' || typeof scalar === 'number' ? String(scalar) : '—', active };
  }
  if (tile.kind === 'live') {
    const readings = liveReadings(tile.live, { sample, focus, ai, peripherals, source: tile.live_source });
    return RICH_LIVE.has(tile.live) ? { readings } : readings;
  }
  if (tile.kind !== 'toggle') return {};
  if (action === 'mute') return { active: audio?.[params.direction === 'input' ? 'input_muted' : 'muted'] };
  if (action === 'media') return { active: media?.status === 'playing' };
  if (action === 'focus') return { active: focus.running, value: focus.running ? focusClock(focus.remaining) : null };
  if (action === 'appearance') return { active: system?.appearance === 'dark' };
  if (action === 'dnd') return { active: system?.dnd === true };
  return {};
}
