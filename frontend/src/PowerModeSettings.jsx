import { useEffect, useId, useState } from 'react';
import { request, sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';
import { SettingsError, SettingsForm, useSettingsDraft } from './SettingsForm.jsx';

export const powerSlots = [
  { key: 'silent', get label() { return t('电源模式·静音'); } },
  { key: 'balanced', get label() { return t('均衡'); } },
  { key: 'performance', get label() { return t('性能'); } },
];

function PowerSlotEditor({ power, onSaved }) {
  const form = useSettingsDraft(power.slots, async (changes) => {
    const result = await sendJson('PUT', '/api/control/power/slots', { ...power.slots, ...changes });
    onSaved(result.slots);
  }, {
    matchField: (detail) => powerSlots.find(({ key }) => detail.startsWith(`电源档位 ${key} `))?.key,
  });

  return <SettingsForm title={t('电源模式')} form={form}>
    {powerSlots.map(({ key, label }) => {
      const assigned = form.values[key] ?? '';
      return <div className="power-mode-settings" key={key}>
        <label className="settings-row">
          <span>{label}</span>
          <select value={assigned} onChange={(event) => form.change({ [key]: event.target.value || null })}>
            <option value="">{t('不显示')}</option>
            {assigned && !power.plans.some(({ guid }) => guid === assigned) &&
              <option value={assigned} disabled>{t('计划不可用')}</option>}
            {power.plans.map(({ guid, name, active }) => <option key={guid} value={guid}>
              {active ? t('{p1}（当前）', { p1: name }) : name}
            </option>)}
          </select>
        </label>
        <SettingsError>{form.errors[key]}</SettingsError>
      </div>;
    })}
  </SettingsForm>;
}

export default function PowerModeSettings({ onSaved, children }) {
  const title = useId();
  const [power, setPower] = useState(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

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

  const usesSlider = power?.overlay?.supported && power.plans.length === 1;
  return <>
    {power && !usesSlider ? <PowerSlotEditor power={power} onSaved={(slots) => {
      setPower({ ...power, slots });
      onSaved?.();
    }} /> : <section className="settings-subsection power-mode-settings" aria-labelledby={title}>
      <h3 id={title}>{t('电源模式')}</h3>
      {loadFailed && <div className="widget-actions">
        <p className="feedback error" role="alert">{t('无法读取电源计划')}</p>
        <Button onClick={() => { setLoadFailed(false); setAttempt((previous) => previous + 1); }}>{t('重试')}</Button>
      </div>}
      {!power && !loadFailed && <p className="muted" role="status">{t('正在读取…')}</p>}
      {usesSlider && <p className="muted">{t('这台电脑使用 Windows 11 的电源模式滑块，Vitals 会直接切换它。')}</p>}
    </section>}
    {children?.(power?.plans)}
  </>;
}
