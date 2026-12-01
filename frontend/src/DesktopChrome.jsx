import { useEffect, useState } from 'react';
import { Copy, Keyboard, Minus, Square, X } from 'lucide-react';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';

export const desktopPlatform = window.__VITALS_DESKTOP_PLATFORM__;
const invoke = window.__TAURI__?.core?.invoke;

export function dragDesktop(event) {
  if (!desktopPlatform || event.button !== 0 || event.target.closest('button, a, input, select, textarea, [role="tablist"]')) return;
  event.preventDefault();
  event.stopPropagation();
  invoke?.('desktop_window_action', { action: event.detail === 2 ? 'toggle_maximize' : 'drag' }).catch(() => {});
}

export default function DesktopChrome() {
  const [maximized, setMaximized] = useState(false);
  useEffect(() => {
    if (desktopPlatform !== 'windows' || !invoke) return undefined;
    let active = true;
    function update() {
      invoke('desktop_window_action', { action: 'is_maximized' }).then((value) => {
        if (active) setMaximized(Boolean(value));
      }).catch(() => {});
    }
    window.addEventListener('resize', update);
    update();
    return () => { active = false; window.removeEventListener('resize', update); };
  }, []);
  if (desktopPlatform !== 'windows') return null;

  const commands = [
    ['minimize', t('最小化窗口'), Minus],
    ['toggle_maximize', t(maximized ? '还原窗口' : '最大化窗口'), maximized ? Copy : Square],
    ['close', t('关闭窗口'), X],
  ];
  return <div className="desktop-caption-controls">
    {commands.map(([action, label, Icon]) => <button type="button" key={action} data-action={action} title={label} aria-label={label}
      onClick={() => invoke?.('desktop_window_action', { action }).then((value) => {
        if (action === 'toggle_maximize') setMaximized(Boolean(value));
      }).catch(() => {})}><Icon size={15} aria-hidden="true" /></button>)}
  </div>;
}

/** Read-only state of this Mac's Deck keyboard control, from what it reports to the Hub. */
export function keyboardControlState(permissions) {
  if (permissions?.keyboard_control_enabled === false) return 'off';
  if (permissions?.keyboard_control_enabled !== true) return 'unknown';
  return permissions.post_event === false ? 'needs-grant' : 'on';
}

const keyboardStateLabels = { on: '已开启', off: '已关闭', 'needs-grant': '已开启，等待 macOS 授权', unknown: '未知', loading: '读取中…' };

/**
 * Mac desktop only. The switch stays in the bundled desktop settings window (v3.2.2 local-consent rule):
 * this network-served page shows the reported state and opens that window, it never changes the setting.
 */
export function KeyboardControlEntry({ hub, devices, loading = false }) {
  const [mode, setMode] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    if (desktopPlatform !== 'macos' || !invoke) return undefined;
    let active = true;
    invoke('get_desktop_mode').then((value) => { if (active) setMode(value); }).catch(() => {});
    return () => { active = false; };
  }, []);
  if (!mode) return null;
  const self = mode.mode === 'hub' ? hub : devices?.find((device) => device.device_id === mode.device_id);
  // /api/agents 未返回前没有可判断的数据，显示"读取中"而不是"未知"。
  const state = loading ? 'loading' : keyboardControlState(self?.snapshot?.permissions ?? self?.permissions);
  return <div className="settings-switches keyboard-entry">
    <div className="settings-row">
      <span>{t('Deck 键盘控制')}</span>
      <span className="keyboard-entry-state" data-state={state}>{t(keyboardStateLabels[state])}</span>
    </div>
    <p className="muted">{t('出于安全考虑，只能在这台 Mac 的桌面设置中开启或关闭。')}</p>
    <Button onClick={async () => {
      setError('');
      try { await invoke('open_keyboard_settings'); }
      catch { setError(t('无法打开桌面设置。')); }
    }}><Keyboard size={16} aria-hidden="true" />{t('在桌面设置中管理')}</Button>
    {error && <p className="feedback error" role="alert">{error}</p>}
  </div>;
}

export function DockSetting() {
  const [value, setValue] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => {
    if (desktopPlatform !== 'macos' || !invoke) return undefined;
    let active = true;
    invoke('get_hide_dock_icon').then((enabled) => { if (active) setValue(enabled); }).catch(() => {});
    return () => { active = false; };
  }, []);
  if (value === null) return null;
  return <div className="settings-switches">
    <label className="settings-row"><span>{t('隐藏 Dock 图标（仅菜单栏显示）')}</span>
      <input type="checkbox" role="switch" checked={value} disabled={busy} onChange={async (event) => {
        const enabled = event.target.checked;
        setBusy(true);
        setError('');
        try { setValue(await invoke('set_hide_dock_icon', { enabled })); }
        catch { setError(t('无法更新 Dock 图标设置。')); }
        finally { setBusy(false); }
      }} />
    </label>
    {error && <p className="feedback error" role="alert">{error}</p>}
  </div>;
}
