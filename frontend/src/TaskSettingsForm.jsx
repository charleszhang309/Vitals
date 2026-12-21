import { useLayoutEffect, useState } from 'react';
import AiTasksSettings from './AiTasksSettings.jsx';
import CodexSettings, { checkedProjects } from './CodexSettings.jsx';
import { codexSettingsSaved } from './aiTasks.js';
import { SettingsForm, useSettingsDraft } from './SettingsForm.jsx';
import { t } from './i18n/messages.js';

const replacements = ['claude_hooks', 'push', 'devices', 'projects'];
// A typed folder will replace the projects list too. Pin its revision from
// the first keystroke, but keep the text available after a conflict.
const pinned = [...replacements, 'path'];

function matchField(field) {
  const [group, name] = field.split('.');
  if (group === 'ai_tasks' && ['claude_hooks', 'push', 'retention_hours'].includes(name)) return name;
  if (['devices', 'projects'].includes(group)) return group;
  if (group === 'codex_tasks' && ['devices', 'projects'].includes(name)) return name;
  return field === 'path' ? 'path' : 'form';
}

export default function TaskSettingsForm({ config, saveConfig, reload, onStateChange, ...props }) {
  const [checking, setChecking] = useState(false);
  const codex = config.codex_tasks;
  const saved = { ...config.ai_tasks, control: codex?.enabled, devices: codex?.devices, projects: codex?.projects, path: '' };

  async function submit({ control, devices, projects, path, ...status }, _, revision) {
    const patch = { revision };
    if (Object.keys(status).length) patch.ai_tasks = status;
    const tasks = {};
    if (control !== undefined) tasks.enabled = control;
    if (devices) tasks.devices = devices;
    if (projects) tasks.projects = projects;
    if (path?.trim()) {
      try {
        tasks.projects = await checkedProjects(projects ?? saved.projects, path);
      } catch (failure) {
        throw Object.assign(new Error(failure.message), { detail: 'path' });
      }
    }
    if (Object.keys(tasks).length) patch.codex_tasks = tasks;
    const result = await saveConfig(patch);
    if (patch.codex_tasks) codexSettingsSaved(result.codex_tasks.enabled, true);
  }

  const draft = useSettingsDraft(saved, submit, {
    revision: config.revision, reload, replacement: pinned, discardOnConflict: replacements, matchField,
  });
  const form = { ...draft, busy: draft.busy || checking };
  useLayoutEffect(() => {
    onStateChange?.({ dirty: form.dirty, busy: form.busy });
  }, [onStateChange, form.dirty, form.busy]);

  return <SettingsForm title={t('AI 任务状态')} form={form} className="task-settings-form"
    actions={form.dirty && <span role="status">{t('有未保存的更改')}</span>}>
    <AiTasksSettings config={config} form={form} {...props} />
    {codex && <CodexSettings form={form} setChecking={setChecking} {...props} />}
  </SettingsForm>;
}
