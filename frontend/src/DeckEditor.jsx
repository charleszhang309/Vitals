import { useEffect, useId, useRef, useState } from 'react';
import { ArrowDown, ArrowUp, ImagePlus, LayoutGrid, Plus, Sparkles, Trash2, X } from 'lucide-react';
import { Button, IconButton, Modal, Segmented } from './ui.jsx';
import { httpUrl, request } from './api.js';
import { getLocale, t } from './i18n/messages.js';
import { CUSTOM_ICON_RE, DECK_ICON_KEYS, DECK_ICONS } from './deckIcons.js';
import { fitsDeckGrid, grids } from './deckLayout.js';
import { copyDeckFields } from './deckJson.js';
import { liveLabels, presetLabels } from './deckTiles.jsx';
import { AppPickerList, appIconUrl, useApps, usePeripherals, useTargetList } from './deckApps.jsx';
import { appKey, templates } from './deckTemplates.js';
import { supports } from './controlDevice.js';

export { liveLabels };

export const palettes = ['slate', 'blue', 'teal', 'green', 'amber', 'pink', 'purple', 'red'];
const typeLabels = { action: '触发键', toggle: '开关键', live: '实时信息键', folder: '文件夹 / 切页' };
export const actionGroups = [
  ['常用', ['app', 'open_url', 'launcher', 'hotkey', 'text']],
  ['桌面与窗口', ['preset', 'window_topmost', 'open_folder', 'desktop', 'screenshot', 'keep_awake', 'clipboard']],
  ['显示与外观', ['brightness', 'appearance', 'dnd']],
  ['音频与媒体', ['mute', 'volume', 'app_volume', 'app_mute', 'audio_device', 'audio_cycle', 'media']],
  ['系统与自动化', ['power', 'focus', 'webhook']],
];
/** The capability a target must report before an action is offered; unknown targets keep everything. */
const actionCapabilities = { app: 'app_launch', brightness: 'brightness', appearance: 'appearance_toggle', dnd: 'dnd_toggle',
  app_volume: 'app_audio', app_mute: 'app_audio', window_topmost: 'window_topmost', open_folder: 'open_folder' };
/** Frontend names for built-in actions whose catalog wording changed. */
const actionNames = { app_volume: '应用音量', app_mute: '应用静音' };
const builtinFolders = [['desktop', '桌面'], ['downloads', '下载文件夹'], ['documents', '文稿'], ['pictures', '图片'],
  ['music', '音乐'], ['videos', '视频'], ['home', '个人文件夹']];
const aiProviders = [['auto', '自动'], ['codex', 'Codex'], ['claude', 'Claude Code'], ['deepseek', 'DeepSeek'],
  ['openai', 'OpenAI'], ['anthropic', 'Anthropic'], ['vitals', 'Vitals']];
const platformNames = { windows: 'Windows', macos: 'macOS' };
const keyNames = { left: '←', right: '→', up: '↑', down: '↓', escape: 'Esc', space: 'Space', tab: 'Tab', enter: 'Enter',
  backspace: 'Backspace', delete: 'Delete', home: 'Home', end: 'End', pageup: 'PgUp', pagedown: 'PgDn' };
const macModifiers = [['ctrl', '⌃'], ['alt', '⌥'], ['shift', '⇧'], ['cmd', '⌘']];
const winModifiers = [['ctrl', 'Ctrl'], ['alt', 'Alt'], ['shift', 'Shift'], ['win', 'Win']];

/** "ctrl+up" → "⌃↑" on macOS, "ctrl+win+left" → "Ctrl+Win+←" on Windows. */
export function formatShortcut(shortcut, platform) {
  if (typeof shortcut !== 'string' || !shortcut) return '';
  const parts = shortcut.toLowerCase().split('+');
  const key = parts.at(-1);
  const keyLabel = keyNames[key] ?? key.toUpperCase();
  const order = platform === 'macos' ? macModifiers : winModifiers;
  const mods = order.filter(([name]) => parts.slice(0, -1).includes(name)).map(([, label]) => label);
  return platform === 'macos' ? `${mods.join('')}${keyLabel}` : [...mods, keyLabel].join('+');
}
const isWebUrl = (value) => {
  try { return ['http:', 'https:'].includes(new URL(value).protocol); } catch { return false; }
};
const plainAction = () => ({ id: 'mute', params: { direction: 'output' } });
const sceneEnterAllowed = (item) => item.on_enter_allowed !== false && item.scene_enter !== false;
const clientActions = new Set(['clipboard', 'focus', 'open_url', 'screenshot']);
const screenshotPresets = new Set(['region_screenshot', 'screenshot_area', 'snipping_tool']);
export const freshTile = () => ({ kind: 'action', title: '', icon: '', color: 'slate', span: 1, steps: [{ action: plainAction(), delay_ms: 0 }] });

function name(label) {
  return typeof label === 'object' && label
    ? label[getLocale()] ?? label[getLocale().slice(0, 2)] ?? label['en-US'] ?? label.en ?? Object.values(label)[0] : t(label);
}

function options(catalog, key, values, audio, lists) {
  if (key === 'audio_device') return (audio?.[values.direction === 'input' ? 'input_devices' : 'devices'] ?? [])
    .map((item) => ({ value: item.id, label: item.name }));
  if (key === 'power') return (catalog?.power_modes ?? []).map((mode) => ({
    value: mode, label: t(({ silent: '静音', balanced: '平衡', performance: '性能' })[mode] ?? mode),
  }));
  if (key === 'launcher' || key === 'webhook') return (catalog?.[key === 'launcher' ? 'launchers' : 'webhooks'] ?? [])
    .map((item) => ({ value: item.id, label: item.name }));
  if (key === 'folder') return [...builtinFolders.map(([value, label]) => ({ value, label: t(label) })),
    ...(catalog?.folders ?? []).map((item) => ({ value: `custom:${item.id}`, label: item.name }))];
  if (key === 'display') return [{ value: 'all', label: t('全部显示器') },
    // Hubs and agents name built-in and numbered displays in Chinese; translate those, keep monitor model names.
    ...(lists?.displays ?? []).map((item) => ({ value: item.id, label: t(item.name) }))];
  return null;
}

/** Shows the chosen app (icon + name) and opens the target's app picker. */
function AppField({ field, value, target, onApp }) {
  const [open, setOpen] = useState(false);
  const chosen = value && target ? value : null;
  const inventory = useApps(target?.device_id, Boolean(target && (chosen || open)));
  return <div className="deck-field"><span>{name(field.name)}</span>
    <button type="button" className="deck-app-field" onClick={() => setOpen(true)} disabled={!target}>
      {chosen && inventory.iconStatus === 'ready'
        ? <img src={appIconUrl(target.device_id, chosen, inventory.revision)} alt="" decoding="async" />
        : <LayoutGrid size={18} aria-hidden="true" />}
      <span>{chosen ? onApp.label ?? t('已选择应用') : t('选择应用…')}</span>
    </button>
    {open && <AppPickerList target={target.device_id} targetName={target.name} inventory={inventory} onClose={() => setOpen(false)}
      onPick={(app) => { setOpen(false); onApp(app); }} />}
  </div>;
}

function Params({ fields, value, set, catalog, audio, platform, lists, target, onApp }) {
  return fields?.map((field) => {
    if (field.type === 'app') return <AppField key={field.id} field={field} value={value[field.id]} target={target} onApp={onApp} />;
    if (field.type === 'audio_app') {
      const listId = `deck-audio-apps-${field.id}`;
      return <label key={field.id} className="deck-field"><span>{name(field.name)}</span>
        <input type="text" list={listId} maxLength={260} autoCapitalize="none" spellCheck={false} placeholder="spotify.exe"
          value={value[field.id] ?? ''} onChange={(event) => set({ ...value, [field.id]: event.target.value.trim().toLowerCase() })} />
        <datalist id={listId}>{(lists?.sessions ?? []).map((item) => <option key={item.app} value={item.app}>{item.name}</option>)}</datalist>
        <small>{t('输入或选择正在播放声音的应用')}</small>
      </label>;
    }
    const actual = value[field.id] ?? field.default ?? '';
    const update = (next) => {
      const values = copyDeckFields(value, field.id);
      if (next === undefined) delete values[field.id];
      else values[field.id] = next;
      if (field.id === 'direction' && 'device_id' in values) delete values.device_id;
      set(values);
    };
    const choices = field.options?.map((item) => ({ ...item, label: field.id === 'preset' && presetLabels[item.value] ? t(presetLabels[item.value]) : name(item.label) }))
      ?? field.choices?.map((item) => ({ value: item, label: String(item) }))
      ?? options(catalog, field.type, value, audio, lists);
    const current = choices?.findIndex((item) => Object.is(item.value, actual));
    const byPlatform = choices?.some((item) => Array.isArray(item.platforms));
    const unsupported = byPlatform && platform && current >= 0 && !choices[current].platforms?.includes(platform);
    // Presets shared by both systems appear in each OS group, so values carry the group to stay unique,
    // and the target's own OS group is listed first and preferred for the selection.
    const groups = byPlatform ? Object.keys(platformNames).sort((a, b) => (b === platform) - (a === platform)) : [];
    const selectedGroup = current >= 0 && byPlatform
      ? groups.find((key) => choices[current].platforms?.includes(key)) : null;
    const selectedValue = current < 0 ? '' : selectedGroup ? `${selectedGroup}:${current}` : String(current);
    const option = (item, index, group) => {
      const keys = group ? formatShortcut(item.shortcuts?.[group], group) : '';
      return <option key={`${group ?? ''}:${index}`} value={group ? `${group}:${index}` : index}>
        {keys ? `${item.label} · ${keys}` : item.label}</option>;
    };
    if (field.type === 'url') {
      const invalid = actual !== '' && !isWebUrl(actual);
      return <label key={field.id} className="deck-field"><span>{name(field.name)}</span>
        <input type="url" inputMode="url" maxLength={2048} autoCapitalize="none" autoCorrect="off" spellCheck={false}
          placeholder="https://" value={actual} aria-invalid={invalid || undefined}
          onChange={(event) => update(event.target.value.trim())} />
        <small className={invalid ? 'deck-field-error' : undefined}>
          {invalid ? t('请输入以 http:// 或 https:// 开头的网址') : t('在目标主机的默认浏览器中打开')}
        </small>
      </label>;
    }
    return <label key={field.id} className="deck-field"><span>{name(field.name)}</span>
      {choices ? <select value={selectedValue} onChange={(event) =>
        update(event.target.value === '' ? undefined : choices[Number(event.target.value.split(':').at(-1))].value)}>
        <option value="">{actual !== '' && current < 0 ? String(actual) : t('请选择')}</option>
        {byPlatform ? groups.map((key) => {
          const items = choices.map((item, index) => [item, index]).filter(([item]) => item.platforms?.includes(key));
          return items.length > 0 && <optgroup key={key} label={platformNames[key]}>
            {items.map(([item, index]) => option(item, index, key))}</optgroup>;
        }) : choices.map((item, index) => option(item, index))}
      </select> : field.type === 'boolean' ? <select value={typeof actual === 'boolean' ? String(actual) : ''}
        onChange={(event) => update(event.target.value === '' ? undefined : event.target.value === 'true')}>
        <option value="">{t('请选择')}</option><option value="true">{t('开启')}</option><option value="false">{t('关闭')}</option>
      </select> : field.type === 'textarea' ? <textarea rows={2} maxLength={field.id === 'body' ? 2048 : 500}
        value={actual} onChange={(event) => update(event.target.value)} />
        : ['integer', 'number'].includes(field.type) ? <input type="number" step={field.type === 'integer' ? 1 : 'any'}
          min={field.minimum} max={field.maximum} value={actual} onChange={(event) =>
            update(event.target.value === '' ? undefined : event.target.valueAsNumber)} />
          : <input type="text" maxLength={500} autoCapitalize="none" value={actual} onChange={(event) => update(event.target.value)} />}
      {unsupported && <small className="deck-field-error">{t('当前目标主机不支持此预设')}</small>}
    </label>;
  });
}

function defaults(fields = []) {
  return Object.fromEntries(fields.filter((field) => field.default != null).map((field) => [field.id, field.default]));
}

function ActionFields({ action, catalog, audio, set, platform, target, onApp, sceneEnter }) {
  const builtins = (catalog?.actions ?? []).filter((item) => !sceneEnter || (sceneEnterAllowed(item) && !clientActions.has(item.id)));
  const targetId = target ? encodeURIComponent(target.device_id) : '';
  const displays = useTargetList(`/api/display/brightness?target=${targetId}`, Boolean(target) && action.id === 'brightness');
  const sessions = useTargetList(`/api/audio/apps?target=${targetId}`, Boolean(target) && ['app_volume', 'app_mute'].includes(action.id));
  const unsupported = (id) => actionCapabilities[id] && target && !supports(target, actionCapabilities[id]);
  const option = (item) => <option key={item.id} value={item.id} disabled={unsupported(item.id) && item.id !== action.id}>
    {unsupported(item.id) ? t('{p1}（此设备不支持）', { p1: name(actionNames[item.id] ?? item.name) }) : name(actionNames[item.id] ?? item.name)}</option>;
  const plugins = (catalog?.plugins ?? []).filter((plugin) => plugin.enabled).map((plugin) => sceneEnter
    ? { ...plugin, actions: plugin.actions.filter(sceneEnterAllowed) } : plugin);
  const plugin = plugins.find((item) => item.id === action.params.plugin_id);
  const spec = action.id === 'plugin' ? plugin?.actions.find((item) => item.id === action.params.action_id)
    : builtins.find((item) => item.id === action.id);
  const fields = sceneEnter ? spec?.parameters?.map((field) => field.id === 'preset' && field.options
    ? { ...field, options: field.options.filter((item) => sceneEnterAllowed(item) && !screenshotPresets.has(item.value)) } : field)
    : spec?.parameters;
  const selected = action.id === 'plugin' ? `plugin:${action.params.plugin_id}:${action.params.action_id}` : action.id;
  return <>
    <label className="deck-field"><span>{t('动作')}</span><select value={selected} onChange={(event) => {
      const [id, pluginId, actionId] = event.target.value.split(':');
      const parameters = id === 'plugin'
        ? plugins.find((item) => item.id === pluginId)?.actions.find((item) => item.id === actionId)?.parameters
        : builtins.find((item) => item.id === id)?.parameters;
      set({ id, params: id === 'plugin' ? { plugin_id: pluginId, action_id: actionId, args: defaults(parameters) } : defaults(parameters) });
    }}>
      {!spec && <option value={selected}>{t('动作暂不可用')}</option>}
      {actionGroups.map(([group, ids]) => {
        const items = ids.map((id) => builtins.find((item) => item.id === id)).filter(Boolean);
        return items.length > 0 && <optgroup key={group} label={t(group)}>
          {items.map(option)}
        </optgroup>;
      })}
      {builtins.some((item) => !actionGroups.some(([, ids]) => ids.includes(item.id))) && <optgroup label={t('其他')}>
        {builtins.filter((item) => !actionGroups.some(([, ids]) => ids.includes(item.id)))
          .map(option)}
      </optgroup>}
      {plugins.filter((item) => item.actions.length).map((item) => <optgroup key={item.id} label={name(item.name)}>
        {item.actions.map((definition) => <option key={definition.id} value={`plugin:${item.id}:${definition.id}`}>{name(definition.name)}</option>)}
      </optgroup>)}
    </select></label>
    <Params fields={fields} value={action.id === 'plugin' ? action.params.args ?? {} : action.params}
      set={(params) => set({ ...action, params: action.id === 'plugin' ? { ...action.params, args: params } : params })}
      catalog={sceneEnter ? { ...catalog, launchers: catalog?.launchers?.filter((item) => sceneEnterAllowed(item) && item.kind !== 'url') } : catalog}
      audio={audio} platform={platform} target={target} onApp={onApp}
      lists={{ displays: displays?.displays, sessions: sessions?.sessions }} />
    {sceneEnter && spec?.restorable === false && <small className="muted">{t('不会恢复')}</small>}
    {unsupported(action.id) && <small className="deck-field-error">{t('当前目标主机不支持此动作')}</small>}
  </>;
}

function StepEditor({ steps, set, catalog, audio, platform, target, onApp, sceneEnter = false, children }) {
  const replace = (index, next) => set(steps.map((step, i) => i === index ? next : step));
  function shift(index, offset) {
    const next = [...steps];
    [next[index], next[index + offset]] = [next[index + offset], next[index]];
    set(next);
  }
  return <>
    {steps.map((step, index) => <fieldset key={index} className="deck-step">
      <legend>{t('步骤 {p1}', { p1: index + 1 })}</legend>
      {(sceneEnter || steps.length > 1) && <div className="deck-step-tools">
        <IconButton label={t('上移')} disabled={!index} onClick={() => shift(index, -1)}><ArrowUp size={15} /></IconButton>
        <IconButton label={t('下移')} disabled={index === steps.length - 1} onClick={() => shift(index, 1)}><ArrowDown size={15} /></IconButton>
        <IconButton label={t('删除步骤')} onClick={() => set(steps.filter((_, i) => i !== index))}><Trash2 size={15} /></IconButton>
      </div>}
      <ActionFields action={step.action} catalog={catalog} audio={audio} platform={platform} target={target} sceneEnter={sceneEnter}
        set={(action) => replace(index, { ...step, action })} onApp={onApp?.(index) ?? ((app) =>
          replace(index, { ...step, action: { id: 'app', params: { app_id: app.id } } }))} />
      {(sceneEnter || steps.length > 1 || step.delay_ms > 0) && <label className="deck-field"><span>{t('步骤前延迟（毫秒）')}</span>
        <input type="number" min="0" max="3000" step="1" value={step.delay_ms}
          onChange={(event) => replace(index, { ...step, delay_ms: Math.max(0, Math.min(3000, Number.parseInt(event.target.value, 10) || 0)) })} />
      </label>}
    </fieldset>)}
    <div className="deck-editor-actions">
      {(sceneEnter || steps.length > 0) && <Button disabled={steps.length >= 8}
        onClick={() => set([...steps, { action: plainAction(), delay_ms: 0 }])}><Plus size={15} />{t('添加步骤')}</Button>}
      {children}
    </div>
  </>;
}

function FeedbackFields({ tile, catalog, set, audio, target, canExpand }) {
  const { devices } = usePeripherals(target?.device_id, tile.live === 'peripherals');
  const usage = useTargetList('/api/ai/usage', tile.live === 'ai');
  const available = new Set((usage?.sources ?? []).filter((item) => item.available).map((item) => item.id));
  const plugins = (catalog?.plugins ?? []).filter((item) => item.enabled);
  const spec = tile.feedback;
  const active = plugins.find((item) => item.id === spec?.plugin_id);
  const field = active?.feedbacks.find((item) => item.id === spec?.feedback_id);
  const selected = spec ? `${spec.plugin_id}:${spec.variable_id ? 'variable_id' : 'feedback_id'}:${spec.variable_id ?? spec.feedback_id}`
    : tile.live ?? '';
  const hasSpec = !spec || (spec.variable_id ? active?.variables.some((item) => item.id === spec.variable_id) : field);
  return <>
    <label className="deck-field"><span>{t('状态来源')}</span><select value={selected} onChange={(event) => {
      const [source, kind, id] = event.target.value.split(':');
      const match = plugins.find((item) => item.id === source)?.feedbacks.find((item) => item.id === id);
      const live = kind ? null : source || null;
      // System Overview needs the width; widen it automatically when the slot to the right is free.
      const span = live === 'ai_tasks' ? 1 : live === 'system' && canExpand ? 2 : tile.span;
      set({ ...tile, live, span, live_source: null,
        feedback: kind ? { plugin_id: source, [kind]: id, args: kind === 'feedback_id' ? defaults(match?.parameters) : {} } : null });
    }}>
      {tile.kind === 'toggle' && <option value="">{t('使用动作状态')}</option>}
      {tile.kind === 'live' && Object.entries(liveLabels).map(([key, label]) => {
        const pending = key === 'system' && !catalog?.live_sources?.includes('system');
        return <option key={key} value={key} disabled={pending && tile.live !== key}>
          {pending ? t('{p1}（需要更新服务）', { p1: t(label) }) : t(label)}
        </option>;
      })}
      {!hasSpec && <option value={selected}>{t('插件暂不可用')}</option>}
      {plugins.map((plugin) => <optgroup key={plugin.id} label={name(plugin.name)}>
        {plugin.feedbacks.map((entry) => <option key={entry.id} value={`${plugin.id}:feedback_id:${entry.id}`}>{name(entry.name)}</option>)}
        {plugin.variables.map((entry) => <option key={`var:${entry.id}`} value={`${plugin.id}:variable_id:${entry.id}`}>{name(entry.name)}</option>)}
      </optgroup>)}
    </select></label>
    <Params fields={field?.parameters} value={spec?.args ?? {}} set={(args) => set({ ...tile, feedback: { ...spec, args } })}
      catalog={catalog} audio={audio} />
    {tile.live === 'ai_tasks' && <small className="deck-field-hint">
      {t('显示 Codex 和 Claude Code 任务状态。轻点查看任务或待处理的请求，按键不会代你批准。')}
    </small>}
    {tile.live === 'ai' && <label className="deck-field"><span>{t('额度来源')}</span>
      <select value={tile.live_source ?? 'auto'} onChange={(event) => set({ ...tile, live_source: event.target.value === 'auto' ? null : event.target.value })}>
        {aiProviders.map(([value, label]) => <option key={value} value={value}
          disabled={value !== 'auto' && usage && !available.has(value) && tile.live_source !== value}>{t(label)}</option>)}
      </select></label>}
    {tile.live === 'peripherals' && <label className="deck-field"><span>{t('设备')}</span>
      <select value={tile.live_source ?? 'lowest'} onChange={(event) => set({ ...tile, live_source: event.target.value === 'lowest' ? null : event.target.value })}>
        <option value="lowest">{t('电量最低的设备')}</option>
        {tile.live_source && !devices?.some((item) => item.id === tile.live_source) && <option value={tile.live_source}>{t('已断开的设备')}</option>}
        {(devices ?? []).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>}
    {tile.live === 'system' && (tile.span ?? 1) === 1 && <small className="deck-field-hint">{t('系统概览建议使用宽键 2×1')}</small>}
  </>;
}

export function TileEditor({ tile, set, onClose, onPreview, onRemove, scenes, scene, ensureFolder, catalog, audio, canExpand, platform, target }) {
  const [pickerOpen, setPickerOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState('');
  const iconFileRef = useRef(null);
  const upload = useRef(null);
  const cover = CUSTOM_ICON_RE.test(tile.icon);

  useEffect(() => () => upload.current?.abort(), []);

  async function uploadIcon(file) {
    if (!file) return;
    upload.current?.abort();
    const controller = new AbortController();
    upload.current = controller;
    setUploading(true);
    setUploadError('');
    try {
      const form = new FormData();
      form.append('file', file);
      const result = await request('/api/deck/icons', { method: 'POST', body: form, signal: controller.signal });
      if (controller.signal.aborted) return;
      set((current) => ({ ...current, icon: result.url }));
      setPickerOpen(false);
    } catch (error) {
      if (!controller.signal.aborted) setUploadError(error.message);
    } finally {
      if (!controller.signal.aborted) {
        setUploading(false);
        if (iconFileRef.current) iconFileRef.current.value = '';
      }
    }
  }
  function changeKind(kind) {
    const target = scenes.find((item) => item.id !== scene.id && item.folder)
      ?? scenes.find((item) => item.id !== scene.id);
    if (kind === 'folder' && !target) {
      ensureFolder((page) => ({ ...tile, kind, live: null, feedback: null, steps: [], page }));
      return;
    }
    const executable = kind === 'action' || kind === 'toggle';
    set({ ...tile, kind, steps: executable ? tile.steps.length ? tile.steps : freshTile().steps : [],
      live: kind === 'live' ? 'cpu' : null, live_source: null, page: kind === 'folder' ? target.id : null, feedback: null });
  }
  return <aside className="deck-editor surface" aria-label={t('配置按键')} onKeyDown={(event) => {
    if (event.key === 'Escape' && !event.nativeEvent.isComposing) { event.stopPropagation(); onClose(); }
  }}>
    <div className="deck-editor-heading"><h2>{t('配置按键')}</h2><IconButton label={t('关闭编辑窗口')} onClick={onClose}><X size={18} /></IconButton></div>
    <label className="deck-field"><span>{t('按键类型')}</span><select value={tile.kind} onChange={(event) => changeKind(event.target.value)}>
      {Object.entries(typeLabels).map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
    </select></label>
    <label className="deck-field"><span>{t('标题')}</span><input value={tile.title} maxLength={40} placeholder={t('自动标题')}
      onChange={(event) => set({ ...tile, title: event.target.value })} /></label>
    <div className="deck-field">
      <span>{t('宽度')}</span>
      <Segmented label={t('宽度')} value={tile.span ?? 1} onChange={(span) => set({ ...tile, span })}
        options={[{ value: 1, label: t('标准键 1×1') }, { value: 2, label: t('宽键 2×1'), disabled: !canExpand || tile.live === 'ai_tasks' }]} />
      {!canExpand && <small>{t('宽键需要同一行右侧有空位')}</small>}
    </div>
    <div className="deck-field">
      <span>{t('图标')}</span>
      {cover && <img className="deck-cover-preview" src={httpUrl(tile.icon).href} alt={t('按键封面预览')} data-span={tile.span ?? 1} />}
      <div className="deck-icon-bar">
        <Button onClick={() => setPickerOpen((open) => !open)}><Sparkles size={15} />{pickerOpen ? t('收起图标库') : t('选择图标')}</Button>
        <Button disabled={uploading} onClick={() => iconFileRef.current?.click()}><ImagePlus size={15} />{uploading ? t('上传中…') : t('上传图片')}</Button>
        {tile.icon && <IconButton label={t('清除图标')} onClick={() => set({ ...tile, icon: '' })}><X size={15} /></IconButton>}
        <input ref={iconFileRef} type="file" accept="image/png,image/jpeg,image/webp,image/svg+xml" hidden
          onChange={(event) => uploadIcon(event.target.files[0])} />
      </div>
      {uploadError && <p className="feedback error" role="alert">{uploadError}</p>}
      {pickerOpen && <div className="deck-icon-picker">
        <div className="deck-icon-grid">
          {DECK_ICON_KEYS.map((key) => {
            const Icon = DECK_ICONS[key];
            const value = `lucide:${key}`;
            return <button type="button" key={key} className="deck-icon-choice" aria-pressed={tile.icon === value}
              title={key} onClick={() => { set({ ...tile, icon: value }); setPickerOpen(false); }}>
              <Icon size={20} strokeWidth={2} />
            </button>;
          })}
        </div>
        <input value={cover || tile.icon?.startsWith('lucide:') ? '' : tile.icon} maxLength={16}
          placeholder={t('或输入 Emoji')} onChange={(event) => set({ ...tile, icon: event.target.value })} />
      </div>}
    </div>
    <div className="deck-palette" role="group" aria-label={t('配色')}>
      {palettes.map((color, index) => <button type="button" key={color} data-deck-color={color}
        aria-label={t(['灰色', '蓝色', '青色', '绿色', '琥珀色', '粉色', '紫色', '红色'][index])}
        aria-pressed={tile.color === color} onClick={() => set({ ...tile, color })} />)}
    </div>
    {tile.kind === 'folder' && <label className="deck-field"><span>{t('目标场景')}</span><select value={tile.page ?? ''}
      onChange={(event) => set({ ...tile, page: event.target.value })}>
      {scenes.filter((item) => item.id !== scene.id).map((item) => <option key={item.id} value={item.id}>{t(item.title)}</option>)}
    </select></label>}
    {['live', 'toggle'].includes(tile.kind) && <FeedbackFields tile={tile} catalog={catalog} set={set} audio={audio}
      target={target} canExpand={canExpand} />}
    <StepEditor steps={tile.steps} set={(steps) => set({ ...tile, steps })} catalog={catalog} audio={audio} platform={platform} target={target}
      onApp={(index) => Object.assign((app) => set({
          ...tile, title: tile.title || app.name, icon: CUSTOM_ICON_RE.test(tile.icon ?? '') ? tile.icon : `app:${app.id}`,
          steps: tile.steps.map((item, i) => i === index ? { ...item, action: { id: 'app', params: { app_id: app.id } } } : item),
        }), { label: tile.title || null })}>
      {tile.steps.length > 0 && <Button onClick={onPreview}>{t('预览')}</Button>}
      <Button onClick={onRemove}><Trash2 size={15} />{t('删除按键')}</Button>
    </StepEditor>
  </aside>;
}

export function SceneEditor({ scene, set, add, remove, hasFolder, canAdd, canRemove, layout, target, foreground, catalog, audio }) {
  const restoreHelp = useId();
  const [picker, setPicker] = useState(null);
  const [conflict, setConflict] = useState('');
  const [pickedNames, setPickedNames] = useState({});
  const apps = scene.auto_apps ?? [];
  const discovery = supports(target, 'apps');
  const inventory = useApps(target.device_id, discovery && (Boolean(picker) || apps.length > 0));
  function pick(app) {
    const id = appKey(app.foreground_id);
    const owner = layout.scenes.find((item) => item.id !== scene.id && item.auto_apps?.some((key) => appKey(key) === id));
    if (owner) {
      setConflict(t('已在“{p1}”场景中使用', { p1: t(owner.title) }));
      return;
    }
    if (!apps.includes(id) && apps.length < 16) set({ ...scene, auto_apps: [...apps, id] });
    setPickedNames((names) => ({ ...names, [id]: app.name }));
    setPicker(null);
  }
  return <div className="deck-scene-editor surface">
    <label className="deck-field"><span>{t('场景名称')}</span><input maxLength={32} value={scene.title}
      onChange={(event) => set({ ...scene, title: event.target.value })} /></label>
    <label className="deck-field"><span>{t('网格')}</span><select value={scene.grid} onChange={(event) => {
      const grid = event.target.value;
      const [cols, rows] = grids[grid];
      set({ ...scene, grid, tiles: scene.tiles.slice(0, cols * rows) });
    }}>
      {Object.entries(grids).map(([key, [cols, rows]]) => <option key={key} value={key} disabled={!fitsDeckGrid(scene, key)}>{cols} × {rows}</option>)}
    </select></label>
    <label className="deck-field deck-folder-field"><input type="checkbox" checked={scene.folder}
      disabled={!scene.folder && !canRemove} onChange={(event) => set({ ...scene, folder: event.target.checked })} /><span>{t('仅在文件夹中显示')}</span></label>
    <Button disabled={!canAdd} onClick={() => add()}><Plus size={15} />{t('新建场景')}</Button>
    <Button disabled={!canAdd} onClick={() => setPicker('templates')}><LayoutGrid size={15} />{t('从模板新建场景')}</Button>
    {canRemove && <Button onClick={remove}><Trash2 size={15} />{t(hasFolder ? '删除场景及其入口' : '删除场景')}</Button>}
    <section className="deck-auto-settings">
      <strong>{t('前台应用自动切换')}</strong>
      <p>{t('这些应用在目标设备前台时，Deck 自动切到此场景。')}</p>
      <div className="deck-rule-chips">{apps.map((id) => {
        const name = inventory.apps?.find((item) => item.foreground_id === id)?.name ?? pickedNames[id]
          ?? (foreground?.app === id ? foreground.name : id);
        return <button className="deck-folder-crumb" key={id} type="button" aria-label={t('移除 {p1}', { p1: name })}
          onClick={() => set({ ...scene, auto_apps: apps.filter((app) => app !== id) })}>{name} ×</button>;
      })}<Button disabled={apps.length >= 16} onClick={() => { setConflict(''); setPicker('apps'); }}>{t('添加应用')}</Button></div>
    </section>
    <details className="deck-auto-settings deck-enter-settings">
      <summary>{t('进入场景时')}</summary>
      <div className="deck-enter-fields">
        <StepEditor sceneEnter steps={scene.on_enter ?? []} set={(on_enter) => set({ ...scene, on_enter })}
          catalog={catalog} audio={audio} target={target} platform={target.platform ?? target.os} />
        <label className="settings-row">
          <span>{t('离开场景时恢复')}</span>
          <input className="toggle-switch" type="checkbox" role="switch" aria-describedby={restoreHelp} checked={Boolean(scene.restore_on_leave)}
            onChange={(event) => set({ ...scene, restore_on_leave: event.target.checked })} />
        </label>
        <small className="muted" id={restoreHelp}>{t('只恢复此场景改动过的设置；你在场景中手动改过的不会被覆盖。')}</small>
      </div>
    </details>
    {picker === 'apps' && <AppPickerList identities target={target.device_id} targetName={target.name}
      inventory={discovery ? inventory : { ...inventory, loading: false, apps: [] }}
      foreground={foreground} conflict={conflict} onPick={pick} onClose={() => setPicker(null)} />}
    {picker === 'templates' && <Modal id="deck-template-picker" title={t('从模板新建场景')} onClose={() => setPicker(null)}>
      <div className="deck-template-grid">{templates.map((template) => <Button key={template.title}
        disabled={!canAdd || Boolean(template.launch && discovery && inventory.loading && !inventory.apps)}
        onClick={() => { add(template, inventory.apps ?? []); setPicker(null); }}>
        <span aria-hidden="true">{template.icon}</span><strong>{t(template.title)}</strong>
        <small>{t(template.launch && discovery && inventory.loading && !inventory.apps ? '正在读取应用列表…' : template.description)}</small>
      </Button>)}</div>
    </Modal>}
  </div>;
}
