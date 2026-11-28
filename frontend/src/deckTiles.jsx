import { Plus } from 'lucide-react';
import { CUSTOM_ICON_RE, DECK_ICONS, PRESET_ICONS } from './deckIcons.js';
import { httpUrl } from './api.js';
import { getLocale, t } from './i18n/messages.js';
import { focusClock } from './useFocusTimer.js';
import { rate } from './format.js';

export const liveLabels = { cpu: 'CPU 负载与温度', gpu: 'GPU 负载与温度', system: '系统概览', focus: '专注计时', ai: 'AI 余量' };
const liveTitles = { cpu: 'CPU', gpu: 'GPU', system: '系统概览', focus: '专注计时', ai: 'AI 余量' };

/* Glyphs that older layouts (and the default layout) stored as text. They are
 * placeholders, not user choices, so the key derives a proper icon from its action. */
const LEGACY_GLYPHS = new Set(['🔈', '🔇', '🔊', '⏱', '⏱️', '⏹', '📷', '🌡', '🌡️', '✦', '✨', '▦', '📁', '▣', '◉',
  '←', '→', '⏮', '⏯', '⏭', '−', '+', '-']);

function pluginLabel(names, fallback) {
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
    const labels = catalog?.actions.find((item) => item.id === 'preset')?.parameters[0]?.options;
    return t(labels?.find((item) => item.value === action.params.preset)?.label ?? '桌面预设');
  }
  if (action?.id === 'open_url') return hostname(action.params.url) || t('打开网址');
  if (action?.id === 'launcher') return catalog?.launchers.find((item) => item.id === action.params.id)?.name ?? t('快捷启动');
  if (action?.id === 'media') return t(({ toggle: '播放 / 暂停', next: '下一首', previous: '上一首' })[action.params.action]);
  if (action?.id === 'volume') return t(action.params.step < 0 ? '音量 −' : '音量 +');
  if (action?.id === 'mute') return t(action.params.direction === 'input' ? '麦克风静音' : '静音');
  if (action?.id === 'desktop') return t(action.params.action === 'lock' ? '锁屏' : '关闭显示器');
  if (action?.id === 'screenshot') return t('看一眼屏幕');
  return t(catalog?.actions.find((item) => item.id === action?.id)?.name ?? '动作');
}

function autoIcon(tile, state) {
  if (tile.kind === 'folder') return 'folder-open';
  if (tile.kind === 'live') return ({ cpu: 'cpu', gpu: 'gpu', system: 'system', focus: 'timer', ai: 'sparkles' })[tile.live] ?? 'gauge';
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
    case 'plugin': return 'plug';
    default: return 'zap';
  }
}

export function KeyIcon({ tile, state }) {
  if (!tile) return <span className="deck-key-empty-plus"><Plus strokeWidth={1.8} /></span>;
  if (CUSTOM_ICON_RE.test(tile.icon)) {
    return <img className="deck-key-cover" src={httpUrl(tile.icon).href} alt="" decoding="async" draggable={false} />;
  }
  const custom = tile.icon?.trim();
  if (custom && !custom.startsWith('lucide:') && !LEGACY_GLYPHS.has(custom)) {
    return <span className="deck-key-glyph deck-key-emoji" aria-hidden="true">{custom}</span>;
  }
  const chosen = custom?.startsWith('lucide:') ? custom.slice(7) : null;
  const key = chosen && Object.hasOwn(DECK_ICONS, chosen) ? chosen : autoIcon(tile, state);
  const Icon = DECK_ICONS[key] ?? DECK_ICONS.zap;
  return <span className="deck-key-glyph" aria-hidden="true"><Icon strokeWidth={2.1} /></span>;
}

const finite = (value) => (Number.isFinite(value) ? value : null);
const clamp = (value) => (value == null ? null : Math.max(0, Math.min(100, value)));
const thermal = (temperature) => temperature == null ? null : temperature >= 85 ? 'hot' : temperature >= 70 ? 'warm' : 'cool';
const reserve = (percent) => percent == null ? null : percent <= 15 ? 'hot' : percent <= 35 ? 'warm' : 'cool';

function memoryPercent(memory) {
  if (!memory) return null;
  if (Number.isFinite(memory.percent)) return memory.percent;
  return memory.total_bytes > 0 && Number.isFinite(memory.used_bytes) ? memory.used_bytes / memory.total_bytes * 100 : null;
}

/** Normalized readings for a live key; every field may be null while data is loading or unsupported. */
export function liveReadings(kind, { sample, focus, ai }) {
  if (kind === 'focus') return { value: focusClock(focus.remaining), active: focus.running };
  if (kind === 'ai') {
    const percent = clamp(finite(ai?.percent));
    return { load: percent, tone: reserve(percent), hint: ai?.window ? t(ai.window === 'seven_day' ? '7 天窗口' : '5 小时窗口') : null };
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
export function LiveReadout({ tile, title, readings }) {
  const Icon = DECK_ICONS[autoIcon(tile, {})] ?? DECK_ICONS.gauge;
  const head = <span className="deck-live-head">
    <span className="deck-live-icon" aria-hidden="true"><Icon strokeWidth={2.2} /></span>
    <span className="deck-live-title">{title}</span>
    {readings.temperature != null && <span className="deck-live-chip numeric" data-tone={readings.tone}>{Math.round(readings.temperature)}°C</span>}
  </span>;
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
  return <span className="deck-live" data-live={tile.live}>
    {head}
    <strong className="deck-live-value numeric">{pct(readings.load)}{readings.load != null && <small>%</small>}</strong>
    <Meter value={readings.load} tone={readings.tone} />
    {readings.hint && <span className="deck-live-hint">{readings.hint}</span>}
  </span>;
}

/** Live keys that get the instrument face instead of a big value. */
export const RICH_LIVE = new Set(['cpu', 'gpu', 'ai', 'system']);

export function tileState(tile, { sample, audio, media, focus, ai, feedback }) {
  if (!tile) return {};
  const params = tile.steps[0]?.action.params;
  const action = tile.steps[0]?.action.id;
  if (tile.feedback) {
    const scalar = typeof feedback === 'object' && feedback !== null ? feedback.value ?? feedback.active : feedback;
    const active = typeof feedback === 'object' && feedback !== null ? feedback.active ?? scalar === true : scalar === true;
    return { value: typeof scalar === 'boolean' ? t(scalar ? '开启' : '关闭') :
      typeof scalar === 'string' || typeof scalar === 'number' ? String(scalar) : '—', active };
  }
  if (tile.kind === 'live') {
    const readings = liveReadings(tile.live, { sample, focus, ai });
    return RICH_LIVE.has(tile.live) ? { readings } : readings;
  }
  if (tile.kind !== 'toggle') return {};
  if (action === 'mute') return { active: audio?.[params.direction === 'input' ? 'input_muted' : 'muted'] };
  if (action === 'media') return { active: media?.status === 'playing' };
  if (action === 'focus') return { active: focus.running, value: focus.running ? focusClock(focus.remaining) : null };
  return {};
}
