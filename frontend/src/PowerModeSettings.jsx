import { useEffect, useId, useState } from 'react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';

const slots = [
  { key: 'silent', get label() { return t('电源模式·静音'); } },
  { key: 'balanced', get label() { return t('均衡'); } },
  { key: 'performance', get label() { return t('性能'); } },
];

export default function PowerModeSettings({ onSaved }) {
  const title = useId();
  const [power, setPower] = useState(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    request('/api/control/power/plans', { signal: controller.signal }).then((data) => {
      if (controller.signal.aborted) return;
      if (Array.isArray(data?.plans) && data.slots) setPower(data);
      else setLoadFailed(true);
    }).catch(() => {
      if (!controller.signal.aborted) setLoadFailed(true);
    });
    return () => controller.abort();
  }, [attempt]);

  async function save(key, guid) {
    setSaving(true);
    setError(false);
    try {
      const result = await sendJson('PUT', '/api/control/power/slots', { ...power.slots, [key]: guid || null });
      setPower({ ...power, slots: result.slots });
      onSaved?.();
    } catch {
      setError(true);
    } finally {
      setSaving(false);
    }
  }

  const usesSlider = power?.overlay?.supported && power.plans.length === 1;
  return <section className="settings-subsection power-mode-settings" aria-labelledby={title}>
    <h3 id={title}>{t('电源模式')}</h3>
    {loadFailed && <div className="widget-actions">
      <p className="feedback error" role="alert">{t('无法读取电源计划')}</p>
      <Button onClick={() => { setLoadFailed(false); setAttempt((previous) => previous + 1); }}>{t('重试')}</Button>
    </div>}
    {!power && !loadFailed && <p className="muted" role="status">{t('正在读取…')}</p>}
    {usesSlider && <p className="muted">{t('这台电脑使用 Windows 11 的电源模式滑块，Vitals 会直接切换它。')}</p>}
    {power && !usesSlider && slots.map(({ key, label }) => {
        const assigned = power.slots[key] ?? '';
        return <label key={key} className="settings-row">
          <span>{label}</span>
          <select value={assigned} disabled={saving} onChange={(event) => save(key, event.target.value)}>
            <option value="">{t('不显示')}</option>
            {assigned && !power.plans.some(({ guid }) => guid === assigned) &&
              <option value={assigned} disabled>{t('计划不可用')}</option>}
            {power.plans.map(({ guid, name, active }) => <option key={guid} value={guid}>
              {active ? t('{p1}（当前）', { p1: name }) : name}
            </option>)}
          </select>
        </label>;
      })}
    {error && <p className="feedback error" role="alert">{t('无法保存电源模式设置。')}</p>}
  </section>;
}
