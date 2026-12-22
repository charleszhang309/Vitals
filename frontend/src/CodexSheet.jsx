import { useCallback, useEffect, useRef, useState } from 'react';
import { request, sendJson } from './api.js';
import { codexEnabled, codexSettingsSaved } from './aiTasks.js';
import { randomId } from './randomId.js';
import { Button, Modal } from './ui.jsx';
import { t } from './i18n/messages.js';
import CodexTask from './CodexTask.jsx';
import './codexTasks.css';

const base = '/api/codex-tasks';
const unavailable = {
  disabled: '已关闭 Codex 任务。',
  offline: '无法连接主机，请检查网络后重试。',
  unsupported: '只有 Windows 主机支持 Codex 任务。',
  codex_missing: '主机上找不到 Codex。',
  codex_version: '主机上的 Codex 版本不受支持。',
  identity_unavailable: '无法验证此设备的身份。',
  device_not_allowed: '此设备无权处理 Codex 任务。',
};

export function useCodexAccess(data, offline, detailOpen, sheet) {
  const [access, setAccess] = useState(null);
  const pending = useRef(null);
  const enabled = codexEnabled(data);
  const revision = data?.codex_tasks_revision;
  const trigger = revision ?? data;
  const revoke = useCallback(reason => {
    pending.current?.abort();
    pending.current = null;
    setAccess({ allowed: false, reason });
  }, []);

  useEffect(() => () => {
    pending.current?.abort();
    pending.current = null;
  }, []);
  useEffect(() => {
    if (!enabled || offline) {
      revoke(offline ? 'offline' : 'disabled');
      return;
    }
    if (pending.current) {
      pending.current.again = true;
      pending.current.revision = revision;
      return;
    }
    const controller = new AbortController();
    controller.revision = revision;
    pending.current = controller;
    queueMicrotask(async () => {
      const { signal } = controller;
      try {
        while (!signal.aborted) {
          controller.again = false;
          const checked = controller.revision;
          const next = await request(base + '/access', { signal });
          if (signal.aborted) return;
          if (checked === controller.revision) {
            if (next.enabled === false) codexSettingsSaved(false);
            setAccess(next.allowed === true && next.enabled
              ? { ...next, revision: checked } : { allowed: false, reason: next.reason });
          }
          if (!controller.again) break;
        }
      } catch (error) {
        if (!signal.aborted) revoke(error.status === 403 ? 'device_not_allowed' : 'offline');
      } finally {
        if (pending.current === controller) pending.current = null;
      }
    });
  }, [trigger, revision, enabled, offline, detailOpen, sheet, revoke]);

  if (offline || !enabled) return { revoke, access: { allowed: false, reason: offline ? 'offline' : 'disabled' } };
  if (access?.allowed && access.revision !== revision) return { revoke, access: { checking: true, allowed: false } };
  return { revoke, access };
}

function NewTask({ projects, hostName, onClose, busy, submit, error, draft, setDraft, attempt }) {
  const { prompt, project, access } = draft;
  const allowed = projects.some(item => item.id === project);
  function start() {
    const body = { prompt, project_id: project, access };
    const key = JSON.stringify(body);
    if (key !== attempt.current?.key) attempt.current = { key, id: randomId() };
    submit(base, { ...body, client_request_id: attempt.current.id });
  }
  return <div className="codex-stack codex-draft">
    <label className="codex-stack"><strong>{t('让 Codex 做什么')}</strong>
      <textarea rows={4} autoComplete="off" spellCheck={false} value={prompt} maxLength={8000}
        disabled={busy} onChange={event => setDraft({ ...draft, prompt: event.target.value })} />
    </label>
    <div className="codex-stack">
      <strong>{t('项目文件夹')}</strong>
      <div className="ai-tasks-device-chips" role="group" aria-label={t('项目文件夹')}>
        {projects.map(item => <button key={item.id} type="button" aria-pressed={item.id === project} disabled={busy}
          onClick={() => setDraft({ ...draft, project: item.id })}><bdi>{item.name}</bdi></button>)}
      </div>
      <small className="muted">{projects.length ? t('只列出你在主机设置里允许的文件夹。') : t('请先在主机设置里添加项目文件夹。')}</small>
    </div>
    <fieldset className="codex-stack" disabled={busy}>
      <legend>{t('Codex 可以做什么')}</legend>
      {['read', 'write'].map(value => <label key={value} className="codex-option">
        <input type="radio" name="codex-access" checked={access === value} onChange={() => setDraft({ ...draft, access: value })} />
        <span>{value === 'read' ? t('只看不改') : t('可以改项目里的文件')}
          <small>{value === 'read' ? t('读文件和回答问题，要改动时会先问你') : t('超出项目文件夹或要联网时会先问你')}</small>
        </span>
      </label>)}
      <small className="muted">{t('不提供“全部放行”。那种权限只能在电脑上的 Codex 里开。')}</small>
    </fieldset>
    <p className="muted">{t('在 {p1} 上运行，用你已登录的 Codex 账号和额度', { p1: hostName || t('主机') })}</p>
    {error && <p role="alert">{error}</p>}
    <div className="codex-actions">
      <Button disabled={busy} onClick={onClose}>{t('取消')}</Button>
      <Button className="primary-button" onClick={start} disabled={busy || !allowed || !prompt.trim()}>{t('开始任务')}</Button>
    </div>
  </div>;
}

function AllowedSheet({ taskId, tasks, access, hostName, onClose, revoke }) {
  const [draft, setDraft] = useState(() => ({ prompt: '', project: access.projects?.[0]?.id, access: 'write' }));
  const attempt = useRef(null);
  const [task, setTask] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState(false);
  const [retry, setRetry] = useState(0);
  const saving = useRef(null);
  const [id, setId] = useState(taskId);
  const path = id && base + '/' + encodeURIComponent(id);
  const revision = tasks?.find(item => item.managed && item.id === 'codex:host:' + id)?.revision;
  // Creation can finish before the first status push. Once advertised, removal
  // means the hub has forgotten the task (expiry or restart).
  const [listed, setListed] = useState(false);
  useEffect(() => {
    if (revision != null) setListed(true);
  }, [revision]);
  const removed = listed && revision == null;
  const stale = !!task && revision > task.revision;
  const needsDetail = !!path && !removed && !access.checking && (!task || stale);
  const update = useCallback(next => {
    setId(next.id);
    setTask(current => current && current.revision > next.revision ? current : next);
    setError('');
  }, []);

  const fail = useCallback(failure => {
    if (failure.status === 403) revoke('device_not_allowed');
    else if (failure.status === 409) {
      if (!failure.task) {
        if (failure.detail !== 'Codex 任务已关闭。') {
          setError(failure.message);
          return;
        }
        codexSettingsSaved(false);
        return revoke('disabled');
      }
      update(failure.task);
      setConflict(true);
    } else if (failure.status === 404) {
      setTask(null);
      setError(t('找不到此任务，主机可能已重启。'));
    } else setError(failure.status === 429 && failure.detail !== '任务记录已满，请稍后重试。'
      ? t('最多同时运行 3 个任务，请稍后重试。') : failure.message);
  }, [update, revoke]);

  const reading = useRef(null);
  useEffect(() => () => {
    reading.current?.abort();
    reading.current = null;
  }, [path, removed, access.checking]);

  useEffect(() => {
    if (!needsDetail) return;
    if (reading.current) {
      reading.current.latest = revision;
      return;
    }
    const controller = new AbortController();
    controller.latest = revision;
    reading.current = controller;
    const { signal } = controller;
    async function read() {
      try {
        while (!signal.aborted) {
          const wanted = controller.latest;
          const next = await request(path, { signal });
          if (signal.aborted) return;
          update(next);
          if (wanted === controller.latest || next.revision >= controller.latest) break;
        }
      } catch (failure) {
        if (!signal.aborted) fail(failure);
      } finally {
        if (reading.current === controller) reading.current = null;
      }
    }
    read();
  }, [path, revision, needsDetail, retry, update, fail]);

  useEffect(() => () => saving.current?.abort(), []);
  useEffect(() => {
    if (!removed) return;
    saving.current?.abort();
    setBusy(false);
    setTask(null);
    setError('');
  }, [removed]);
  async function submit(url, body) {
    if (!access.allowed || saving.current || (stale && url !== path + '/interrupt')) return;
    const controller = new AbortController();
    saving.current = controller;
    setBusy(true);
    setError('');
    setConflict(false);
    try {
      const next = await sendJson('POST', url, body, { signal: controller.signal });
      if (!controller.signal.aborted) update(next);
    } catch (failure) {
      if (!controller.signal.aborted) fail(failure);
    } finally {
      saving.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  if (access.checking) return <Modal id="codex-checking" dismissDisabled={busy} className="detail-dialog"
    title={t('Codex 任务')} focusBodyOnOpen onClose={onClose}><p role="status">{t('正在读取…')}</p></Modal>;
  if (removed) return <Modal id="codex-expired" className="detail-dialog" title={t('Codex 任务')} focusBodyOnOpen onClose={onClose}>
    <p role="alert">{t('找不到此任务，主机可能已重启。')}</p>
  </Modal>;
  if (task) return <CodexTask task={task} onChangesFailure={fail} submitting={busy} hostName={hostName} onClose={onClose} busy={busy || stale} error={error} conflict={conflict}
    retry={stale && error ? () => setRetry(n => n + 1) : null}
    interrupt={() => submit(path + '/interrupt', {})}
    respond={body => submit(path + '/requests/' + encodeURIComponent(task.request.id), body)} />;
  return <Modal id="codex-start" dismissDisabled={busy} className="detail-dialog ai-tasks-dialog codex-dialog codex-start"
    focusBodyOnOpen title={id ? t('Codex 任务') : t('新 Codex 任务')} onClose={onClose}>
    {id ? error ? <div role="alert">{error} <Button onClick={() => setRetry(n => n + 1)}>{t('重试')}</Button></div>
      : <p role="status">{t('正在读取…')}</p>
      : <NewTask projects={access.projects} draft={draft} setDraft={setDraft} attempt={attempt}
        hostName={hostName} busy={busy} error={error} submit={submit} onClose={onClose} />}
  </Modal>;
}

// Keep all sensitive state below this boundary. Losing access unmounts it immediately.
export default function CodexSheet(props) {
  const allowed = props.access?.allowed && (props.taskId || props.access.available);
  return allowed || props.access?.checking ? <AllowedSheet key={props.taskId} {...props} />
    : <Modal id="codex-denied" className="detail-dialog" focusBodyOnOpen title={t('Codex 任务')} onClose={props.onClose}>
      <p role="alert">{t(unavailable[props.access?.reason] ?? unavailable.device_not_allowed)}</p>
    </Modal>;
}
