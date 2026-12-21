import { useId } from 'react';
import { t } from './i18n/messages.js';
import { Info } from 'lucide-react';
import { SettingsError, SettingsForm, useSettingsDraft } from './SettingsForm.jsx';
import { DeviceDot } from './RemoteDevice.jsx';
import { Button, Segmented } from './ui.jsx';
import { aiTaskDeviceId, aiTaskToolLabel, useAiTasks } from './aiTasks.js';
import './aiTasks.css';

const retentionOptions = [6, 12, 24];
const groupStyle = { display: 'grid', gap: 12, padding: 12, border: '1px solid var(--border)', borderRadius: 14,
  background: 'var(--surface)' };
const replacementFields = ['claude_hooks', 'push'];
const defaultPush = { enabled: false, needs_user: true, completed: true, error: true };
const hookErrors = new Map([
  ['Invalid Claude Code settings', 'Claude Code 设置格式无效'],
  ['Could not read Claude Code settings', '无法读取 Claude Code 设置'],
  ['Invalid Vitals hook command', 'Vitals 钩子命令无效'],
  ['Claude Code settings changed during update', '更新期间 Claude Code 设置已变更'],
  ['Could not update Claude Code settings', '无法更新 Claude Code 设置'],
]);

export function SettingSwitch({ label, checked, onChange, status, disabled }) {
  const id = useId();
  return <label className="settings-row">
    <span style={{ display: 'grid', gap: 3 }}><span id={id}>{label}</span>
      {status && <small id={`${id}-status`} className="muted" style={{ fontWeight: 400 }}>{status}</small>}</span>
    <input className="toggle-switch" type="checkbox" role="switch" checked={checked} disabled={disabled}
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

export default function AiTasksSettings({ config, saveConfig, reload, devices, onNotifications }) {
  const retentionErrorId = useId();
  const saved = config.ai_tasks;
  const { data } = useAiTasks(saved.enabled);
  const form = useSettingsDraft(saved, (changes, _, revision) => saveConfig({ revision, ai_tasks: changes }), {
    revision: config.revision, reload, replacement: replacementFields, discardOnConflict: replacementFields,
    matchField: (field) => field.startsWith('ai_tasks.claude_hooks') ? 'claude_hooks'
      : field === 'ai_tasks.retention_hours' ? 'retention_hours' : undefined,
  });
  const { values } = form;
  const push = values.push ?? defaultPush;
  const configured = ['bark', 'json'].includes(config.webhook?.kind);
  const changePush = key => checked => form.change({ push: { ...push, [key]: checked } });
  const knownDevices = new Map(devices.filter(({ device_id, platform }) => device_id !== 'hub' || platform === 'windows')
    .map(({ device_id, name, online }) => [aiTaskDeviceId(device_id), { device_name: name, online }]));
  const collecting = saved.enabled && data?.enabled === true;
  if (collecting) for (const device of data.devices ?? []) knownDevices.set(device.device_id, device);
  const counts = new Map();
  if (collecting) for (const { device_id } of data.tasks ?? []) counts.set(device_id, (counts.get(device_id) ?? 0) + 1);
  const hours = [...new Set([...retentionOptions, saved.retention_hours, values.retention_hours])].sort((a, b) => a - b);

  function changeHook(deviceId, checked) {
    const claude_hooks = { ...values.claude_hooks, [deviceId]: checked };
    if (!checked && !Object.hasOwn(saved.claude_hooks, deviceId)) delete claude_hooks[deviceId];
    form.change({ claude_hooks });
  }

  return <SettingsForm title={t('AI 任务状态')} form={form}>
    <p className="widget-muted">{t('在总览上看到 Codex 和 Claude Code 正在做什么、哪个在等你。会话记录留在各设备上；只有项目文件夹名、第一句话的前 40 个字和任务状态会经主机发给你的设备，只保存在内存里，不写入磁盘。')}</p>
    <div className="settings-switches" style={groupStyle}>
      <SettingSwitch label={t('开启 AI 任务状态')} status={t('所有设备一起开启。关闭时不运行任何采集。')}
        checked={values.enabled} onChange={(enabled) => form.change({ enabled })} />
      <SettingSwitch label={aiTaskToolLabel('codex')} checked={values.codex} disabled={!values.enabled}
        onChange={(codex) => form.change({ codex })} />
      <SettingSwitch label={aiTaskToolLabel('claude_code')} checked={values.claude_code} disabled={!values.enabled}
        onChange={(claude_code) => form.change({ claude_code })} />
      <div className="settings-row">
        <span>{t('保留已结束的任务')}</span>
        <Segmented label={t('保留已结束的任务')} value={values.retention_hours}
          describedBy={form.errors.retention_hours ? retentionErrorId : undefined}
          options={hours.map(value => ({ value, label: t('{p1} 小时', { p1: value }) }))}
          onChange={(retention_hours) => form.change({ retention_hours })} />
      </div>
      <SettingsError id={retentionErrorId}>{form.errors.retention_hours}</SettingsError>
    </div>
    <div className="settings-switches" role="group" aria-label={t('手机推送')} style={groupStyle}>
      <h4 style={{ margin: 0 }}>{t('手机推送')}</h4>
      <div className="settings-row">
        <span className="widget-muted">{configured ? t('已配置推送渠道') : t('尚未配置推送渠道')}</span>
        {!configured && <Button onClick={onNotifications}>{t('前往通知设置')}</Button>}
      </div>
      <SettingSwitch label={t('开启手机推送')} checked={push.enabled} onChange={changePush('enabled')} />
      <SettingSwitch label={t('需要批准或回答')} checked={push.needs_user} disabled={!push.enabled}
        status={t('等待 15 秒后仍未处理时提醒一次。')} onChange={changePush('needs_user')} />
      <SettingSwitch label={t('任务完成')} checked={push.completed} disabled={!push.enabled}
        status={t('从 Vitals 启动的任务完成时都会推送。其他任务仅在本轮运行至少 2 分钟后完成时推送。')}
        onChange={changePush('completed')} />
      <SettingSwitch label={t('任务失败或意外停止')} checked={push.error} disabled={!push.enabled}
        onChange={changePush('error')} />
      <p className="widget-muted">{t('推送经过你设置的推送服务（例如 Bark 服务器），会带上状态、项目名和设备名，不含命令和对话内容。')}</p>
    </div>
    <div className="settings-fields" style={{ gap: 8 }}>
      <h4 style={{ margin: 0 }}>{t('设备')}</h4>
      <p className="widget-muted">{t('开启后，Vitals 会先备份该设备已有的 ~/.claude/settings.json，再写入 Vitals 钩子条目。关闭后只移除 Vitals 条目。')}</p>
      <div className="settings-device-list" style={groupStyle}>
        {knownDevices.size === 0 && <p className="widget-muted">{t('没有可设置钩子的设备')}</p>}
        {[...knownDevices].map(([id, device]) => {
          const desired = values.claude_hooks[id] === true;
          const status = !device.online ? t('离线') : device.collecting
            ? t('采集中 · {p1} 个任务', { p1: counts.get(id) ?? 0 }) : t('未采集');
          return <div key={id} style={{ display: 'grid', gap: 4 }}>
            <div className="settings-row" style={{ minHeight: 0, flexWrap: 'wrap' }}>
              <span style={{ display: 'flex', alignItems: 'center', gap: 7 }}><DeviceDot online={device.online} />
                <bdi>{device.device_name}</bdi>{id === 'host' && t('（主机）')}</span>
              <small className={device.online && device.collecting ? 'ai-task-collecting' : 'muted'}>{status}</small>
            </div>
            <div className="settings-row" style={{ minHeight: 0 }}>
              <small className="muted">{t('Claude Code 钩子：{p1}', { p1: hookStatus(device) })}</small>
              <Button style={{ minHeight: 30, padding: '4px 10px', fontSize: 12, flexShrink: 0 }}
                aria-label={desired ? t('移除{p1}的钩子', { p1: device.device_name }) : t('安装{p1}的钩子', { p1: device.device_name })}
                onClick={() => changeHook(id, !desired)}>{desired ? t('移除钩子') : t('安装钩子')}</Button>
            </div>
          </div>;
        })}
      </div>
      <SettingsError>{form.errors.claude_hooks}</SettingsError>
    </div>
    <p style={{ display: 'flex', alignItems: 'flex-start', gap: 10, padding: '12px 14px', borderRadius: 12,
      background: 'color-mix(in srgb, var(--blue) 10%, var(--surface))', fontSize: 13, lineHeight: 1.5 }}>
      <Info size={18} aria-hidden="true" style={{ flexShrink: 0, color: 'var(--link)' }} />
      {t('开启后，“AI 任务”卡片会自动出现在各设备的总览上；如果某台设备之前在“编辑布局”里关过它，需要在那里重新打开。')}
    </p>
  </SettingsForm>;
}
