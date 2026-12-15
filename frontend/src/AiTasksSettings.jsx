import { useId } from 'react';
import { t } from './i18n/messages.js';
import { SettingsError, SettingsField, SettingsForm, useSettingsDraft } from './SettingsForm.jsx';
import { aiTaskDeviceId, aiTaskToolLabel, useAiTasks } from './aiTasks.js';
import './aiTasks.css';

const retentionOptions = Array.from({ length: 72 }, (_, index) => index + 1);
const hookMapFields = ['claude_hooks'];
const hookErrors = new Map([
  ['Invalid Claude Code settings', 'Claude Code 设置格式无效'],
  ['Could not read Claude Code settings', '无法读取 Claude Code 设置'],
  ['Invalid Vitals hook command', 'Vitals 钩子命令无效'],
  ['Claude Code settings changed during update', '更新期间 Claude Code 设置已变更'],
  ['Could not update Claude Code settings', '无法更新 Claude Code 设置'],
]);

function SettingSwitch({ label, checked, onChange, status }) {
  const id = useId();
  return <label className="settings-row ai-tasks-setting-row">
    <span><span id={id}>{label}</span>{status && <small id={`${id}-status`} className="muted">{status}</small>}</span>
    <input className="toggle-switch" type="checkbox" role="switch" checked={checked}
      aria-labelledby={id} aria-describedby={status ? `${id}-status` : undefined}
      onChange={(event) => onChange(event.target.checked)} />
  </label>;
}

function hookStatus(device) {
  const hooks = device?.hooks;
  if (hooks?.error) return t('钩子错误 · {p1}', { p1: t(hookErrors.get(hooks.error) ?? '无法更新 Claude Code 钩子') });
  if (hooks?.installed === true) return t('已安装');
  if (hooks?.installed === false) return t('未安装');
  return t('尚未报告安装状态');
}

export default function AiTasksSettings({ config, saveConfig, reload, devices }) {
  const saved = config.ai_tasks;
  const { data } = useAiTasks(saved.enabled);
  const form = useSettingsDraft(saved, (changes, _, revision) => saveConfig({ revision, ai_tasks: changes }), {
    revision: config.revision, reload, replacement: hookMapFields, discardOnConflict: hookMapFields,
    matchField: (field) => field.startsWith('ai_tasks.claude_hooks') ? 'claude_hooks'
      : field === 'ai_tasks.retention_hours' ? 'retention_hours' : undefined,
  });
  const { values } = form;
  const knownDevices = new Map(devices.filter(({ device_id, platform }) => device_id !== 'hub' || platform === 'windows')
    .map(({ device_id, name }) => [aiTaskDeviceId(device_id), { device_name: name }]));
  if (saved.enabled) for (const device of data?.devices ?? []) knownDevices.set(device.device_id, device);

  function changeHook(deviceId, checked) {
    const claude_hooks = { ...values.claude_hooks, [deviceId]: checked };
    if (!checked && !Object.hasOwn(saved.claude_hooks, deviceId)) delete claude_hooks[deviceId];
    form.change({ claude_hooks });
  }

  return <SettingsForm title={t('AI 任务状态')} form={form}>
    <SettingSwitch label={t('开启 AI 任务状态')} checked={values.enabled} onChange={(enabled) => form.change({ enabled })} />
    <SettingSwitch label={aiTaskToolLabel('codex')} checked={values.codex} onChange={(codex) => form.change({ codex })} />
    <SettingSwitch label={aiTaskToolLabel('claude_code')} checked={values.claude_code}
      onChange={(claude_code) => form.change({ claude_code })} />
    <SettingsField as="select" label={t('任务保留时间')} value={values.retention_hours} error={form.errors.retention_hours}
      onChange={(event) => form.change({ retention_hours: Number(event.target.value) })}>
      {retentionOptions.map((hours) => <option key={hours} value={hours}>{t('{p1} 小时', { p1: hours })}</option>)}
    </SettingsField>
    <div className="ai-tasks-hook-settings">
      <h4>{t('Claude Code 钩子')}</h4>
      <p className="widget-muted">{t('开启后，Vitals 会先备份该设备已有的 ~/.claude/settings.json，再写入 Vitals 钩子条目。关闭后只移除 Vitals 条目。')}</p>
      {knownDevices.size === 0 && <p className="widget-muted">{t('没有可设置钩子的设备')}</p>}
      {[...knownDevices].map(([id, device]) => <SettingSwitch key={id} label={<bdi>{device.device_name}</bdi>}
        checked={values.claude_hooks[id] === true} status={hookStatus(device)} onChange={(checked) => changeHook(id, checked)} />)}
      <SettingsError>{form.errors.claude_hooks}</SettingsError>
    </div>
  </SettingsForm>;
}
