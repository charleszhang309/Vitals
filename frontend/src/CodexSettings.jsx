import { useState } from 'react';
import { postJson } from './api.js';
import { codexSettingsSaved } from './aiTasks.js';
import { SettingSwitch } from './AiTasksSettings.jsx';
import { SettingsError, SettingsField, SettingsForm, useSettingsDraft, useSettingsResource } from './SettingsForm.jsx';
import { randomId } from './randomId.js';
import { Button, Modal } from './ui.jsx';
import { t } from './i18n/messages.js';
import './codexTasks.css';

const lists = ['devices', 'projects'];

export default function CodexSettings({ config, saveConfig, reload, hostName, platform }) {
  const [confirm, setConfirm] = useState(false);
  const [path, setPath] = useState('');
  const [error, setError] = useState('');
  const [checking, setChecking] = useState(false);
  const supported = platform === 'windows';
  const form = useSettingsDraft(config.codex_tasks, async (changes, _, revision) => {
    const saved = await saveConfig({ revision, codex_tasks: changes });
    codexSettingsSaved(saved.codex_tasks.enabled, true);
  }, {
    revision: config.revision, reload, replacement: lists, discardOnConflict: lists,
    matchField: field => lists.find(name => field.startsWith('codex_tasks.' + name)) ?? 'form',
  });
  const { devices, projects, enabled } = form.values;
  const nodes = useSettingsResource(supported && enabled ? '/api/setup/codex-tasks/devices' : null);
  const known = new Map([...devices, ...(nodes.data?.devices ?? [])].map(device => [device.node_id, device]));

  async function addProject() {
    if (!path.trim() || checking || projects.length >= 20) return;
    setChecking(true);
    setError('');
    try {
      const result = await postJson('/api/setup/codex-tasks/check-project', { path: path.trim() });
      if (projects.some(item => item.path.toLowerCase() === result.path.toLowerCase())) {
        setError(t('已添加此文件夹。'));
        return;
      }
      form.change({ projects: [...projects, { id: randomId(), name: result.name, path: result.path }] });
      setPath('');
    } catch (failure) {
      setError(failure.message);
    } finally {
      setChecking(false);
    }
  }

  return <SettingsForm title={t('从 Vitals 控制任务')} form={{ ...form, busy: form.busy || checking }}>
    <p className="widget-muted">{t('只能在主机上修改。和任务状态分开，默认关闭。')}</p>
    <div className="codex-settings">
      <SettingSwitch label={t('允许启动和处理 Codex 任务')} checked={enabled} disabled={!supported && !enabled}
        status={supported ? t('关闭时不运行 Codex 后台服务') : t('只有 Windows 主机支持 Codex 任务。')}
        onChange={value => value ? setConfirm(true) : form.change({ enabled: false })} />
    </div>
    {confirm && <Modal id="codex-enable" title={t('开启 Codex 任务？')} focusBodyOnOpen onClose={() => setConfirm(false)}>
      <p>{t('允许的设备可以通过 Codex 在这台电脑上运行命令。')}</p>
      <div className="codex-actions">
        <Button onClick={() => setConfirm(false)}>{t('取消')}</Button>
        <Button className="primary-button" onClick={() => { form.change({ enabled: true }); setConfirm(false); }}>{t('确认开启')}</Button>
      </div>
    </Modal>}
    {enabled && supported && <>
      <h4>{t('哪些设备可以启动和批准')}</h4>
      <div className="codex-settings">
        <div className="settings-row"><span>{hostName}{t('（主机）')}<small>{t('始终可以')}</small></span>
          <span className="ai-task-collecting">{t('已允许')}</span></div>
        {[...known.values()].sort((a, b) => Number(!!b.online) - Number(!!a.online) || a.name.localeCompare(b.name))
          .map(({ name, node_id, online, os }) => {
          const checked = devices.some(item => item.node_id === node_id);
          return <SettingSwitch key={node_id} label={name} checked={checked} disabled={!checked && devices.length >= 20}
            status={[os, online ? t('在线') : t('离线'), checked ? t('通过 Tailscale 识别') : t('只能查看状态')].filter(Boolean).join(' · ')}
            onChange={value => form.change({ devices: value ? [...devices, { node_id, name }]
              : devices.filter(item => item.node_id !== node_id) })} />;
        })}
        {!nodes.data && !nodes.error && <p role="status">{t('正在读取…')}</p>}
        {(nodes.error || nodes.data?.error) && <div><SettingsError>{nodes.error || t('无法读取 Tailscale 设备列表。')}</SettingsError>
          <Button onClick={nodes.retry}>{t('重试')}</Button></div>}
        <SettingsError>{form.errors.devices}</SettingsError>
      </div>
      <h4>{t('允许的项目文件夹')}</h4>
      <div className="codex-settings">
        {projects.map(project => <div key={project.id} className="settings-row">
          <span>{project.name}<small>{project.path}</small></span>
          <Button onClick={() => form.change({ projects: projects.filter(item => item.id !== project.id) })}>{t('移除')}</Button>
        </div>)}
        {projects.length < 20 && <div className="codex-add">
          <SettingsField label={t('文件夹路径')} value={path} autoComplete="off" spellCheck={false} error={error}
            onChange={event => { setPath(event.target.value); setError(''); }}
            onKeyDown={event => {
              if (event.key === 'Enter' && !event.nativeEvent.isComposing) { event.preventDefault(); addProject(); }
            }} />
          <Button disabled={!path.trim() || checking} onClick={addProject}>{t('添加文件夹')}</Button>
        </div>}
        <SettingsError>{form.errors.projects}</SettingsError>
      </div>
    </>}
    <p className="widget-muted">{t('Vitals 只在内存中保留任务详情，仅允许主机和获准的 Tailscale 设备查看。审计日志只保存时间、设备、操作类型和结果等元数据。Codex 会在主机上另行保存本地会话历史。')}</p>
  </SettingsForm>;
}
