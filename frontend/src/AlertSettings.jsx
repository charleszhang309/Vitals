import { useEffect, useId, useRef, useState } from 'react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { alertInputValue, alertSettingValue } from './alertHelpers.js';
import './alerts.css';

const SETTINGS = '/api/alerts/settings';

function Threshold({ name, label, unit, value, min, max, busy, save }) {
  const errorId = useId();
  const [draft, setDraft] = useState(null);
  const [error, setError] = useState('');

  async function commit(event) {
    if (draft === null) return;
    const input = event.currentTarget.valueAsNumber;
    if (!Number.isFinite(input) || input < min || input > max) {
      setError(t('请输入 {p1} 到 {p2} 之间的数值。', { p1: min, p2: max }));
      return;
    }
    const next = alertSettingValue(name, input);
    if (input === alertInputValue(name, value) || await save({ [name]: next })) {
      setDraft(null);
      setError('');
    } else {
      setError(t('无法保存告警设置，请重试。'));
    }
  }

  return <div className="alert-threshold">
    <label className="settings-row">
      <span>{label}</span>
      <span className="alert-threshold-value">
        <input type="number" className="numeric" min={min} max={max} step="any" disabled={busy}
          value={draft ?? alertInputValue(name, value)}
          aria-invalid={Boolean(error)} aria-describedby={error ? errorId : undefined}
          onChange={(event) => { setDraft(event.target.value); setError(''); }}
          onBlur={commit} onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              event.currentTarget.blur();
            }
          }} />
        <span className="muted">{unit}</span>
      </span>
    </label>
    {error && <p className="feedback error" id={errorId} role="alert">{error}</p>}
  </div>;
}

export default function AlertSettings() {
  const [settings, setSettings] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const saving = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    request(SETTINGS, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setSettings(result); })
      .catch((failure) => { if (!controller.signal.aborted) setError(failure.message); });
    return () => controller.abort();
  }, []);

  async function save(update) {
    if (saving.current) return false;
    saving.current = true;
    setBusy(true);
    setError('');
    try {
      setSettings(await sendJson('PATCH', SETTINGS, update));
      return true;
    } catch (failure) {
      if (update.enabled) setError(failure.message);
      return false;
    } finally {
      saving.current = false;
      setBusy(false);
    }
  }

  if (!settings) return error ? <p className="feedback error" role="alert">{error}</p>
    : <p className="muted" role="status">{t('正在读取…')}</p>;

  const kinds = [
    ['cpu_temperature', t('CPU 温度')],
    ['gpu_temperature', t('GPU 温度')],
    ['disk_space', t('磁盘空间')],
    ['peripheral_battery', t('外设低电量')],
  ];
  const thresholds = [
    ['cpu_temperature_c', t('CPU 温度上限'), t('°C'), 40, 110],
    ['gpu_temperature_c', t('GPU 温度上限'), t('°C'), 40, 110],
    ['temperature_seconds', t('持续时间'), t('秒'), 0, 3600],
    ['disk_free_gib', t('磁盘剩余空间低于'), t('GiB'), 1, 2000],
    ['peripheral_battery_percent', t('外设电量低于'), t('%'), 5, 50],
    ['cooldown_seconds', t('同一告警的冷却时间'), t('分钟'), 1, 1440],
  ];

  return <div className="settings-switches alert-settings">
    {kinds.map(([kind, label]) => <label className="settings-row" key={kind}>
      <span>{label}</span>
      <input className="toggle-switch" type="checkbox" role="switch" checked={settings.enabled[kind]}
        disabled={busy} onChange={(event) => save({ enabled: { [kind]: event.target.checked } })} />
    </label>)}
    {error && <p className="feedback error" role="alert">{error}</p>}
    <div className="alert-thresholds">
      {thresholds.map(([name, label, unit, min, max]) => <Threshold key={name}
        name={name} label={label} unit={unit} min={min} max={max} value={settings[name]} busy={busy} save={save} />)}
    </div>
    {!settings.push_configured && <p className="muted">{t('尚未配置 Bark 或 Webhook，告警只会记录在历史中。')}</p>}
  </div>;
}
