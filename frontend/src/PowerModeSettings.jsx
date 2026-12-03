import { useId } from 'react';
import { sendJson } from './api.js';
import { t } from './i18n/messages.js';
import { Button } from './ui.jsx';
import { SettingsError, SettingsForm, useSettingsDraft, useSettingsResource } from './SettingsForm.jsx';

export const powerSlots = [
  { key: 'silent', get label() { return t('电源模式·静音'); } },
  { key: 'balanced', get label() { return t('均衡'); } },
  { key: 'performance', get label() { return t('性能'); } },
];

function PowerSlotEditor({ power, onSaved, reload }) {
  const form = useSettingsDraft(power.slots, async (changes, _, revision) => {
    const result = await sendJson('PUT', '/api/control/power/slots', { ...power.slots, ...changes, revision });
    onSaved(result);
  }, {
    replacement: powerSlots.map(({ key }) => key), revision: power.revision, reload,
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
  const resource = useSettingsResource('/api/control/power/plans');
  const power = Array.isArray(resource.data?.plans) && resource.data.slots ? resource.data : null;
  const loadFailed = !power && (resource.error || resource.data);

  const usesSlider = power?.overlay?.supported && power.plans.length === 1;
  return <>
    {power && !usesSlider ? <PowerSlotEditor power={power} reload={resource.reload} onSaved={(result) => {
      resource.setData((previous) => ({ ...previous, ...result }));
      onSaved?.();
    }} /> : <section className="settings-subsection power-mode-settings" aria-labelledby={title}>
      <h3 id={title}>{t('电源模式')}</h3>
      {loadFailed && <div className="widget-actions">
        <p className="feedback error" role="alert">{t('无法读取电源计划')}</p>
        <Button onClick={resource.retry}>{t('重试')}</Button>
      </div>}
      {!power && !loadFailed && <p className="muted" role="status">{t('正在读取…')}</p>}
      {usesSlider && <p className="muted">{t('这台电脑使用 Windows 11 的电源模式滑块，Vitals 会直接切换它。')}</p>}
    </section>}
    {children?.(power?.plans)}
  </>;
}
