import { useRef, useState } from 'react';
import { codexEnabled, useAiTasks, useVisibleAiTaskClock, viewedCompletion, visibleAiTasks } from './aiTasks.js';
import AiTasksDetail from './AiTasksDetail.jsx';
import CodexSheet, { useCodexAccess } from './CodexSheet.jsx';
import { Modal } from './ui.jsx';
import { t } from './i18n/messages.js';
import './aiTasks.css';

function needsUser(task) {
  return task.state === 'needs_user' && task.detail !== 'quiet';
}

const ended = task => task.ended_at ?? task.last_activity_at;

export function deckTaskState(data, now) {
  if (!data?.enabled && !codexEnabled(data)) return { state: 'off', value: '—', hint: t('未开启') };
  const tasks = visibleAiTasks(data);
  const pending = tasks.filter(needsUser);
  if (pending.length) {
    const questions = pending.filter(task => task.detail === 'question').length;
    const hint = !questions ? t('等你批准') : questions === pending.length ? t('等你回答') : t('需要你');
    return { state: 'needs_user', value: pending.length, hint };
  }
  const errors = tasks.filter(task => task.state === 'error' && task.detail !== 'interrupted')
    .sort((a, b) => ended(b) - ended(a));
  const failed = errors.find(task => task.detail !== 'stale');
  if (failed) return { state: 'error', value: '!', hint: [t('出错'), failed.project].filter(Boolean).join(' · ') };
  const running = tasks.filter(task => task.state === 'running' || (task.state === 'needs_user' && task.detail === 'quiet'));
  if (running.length) {
    const start = Math.min(now, ...running.map(task => task.turn_started_at ?? task.last_activity_at ?? now));
    return { state: 'running', value: running.length, unit: t('运行中'),
      hint: t('最久 {p1} 分钟', { p1: Math.floor((now - start) / 60_000) }) };
  }
  // Normal telemetry renders expire the badge; no clock runs for finished tasks.
  const latest = tasks.filter(task => task.state === 'completed' && now - ended(task) < 30 * 60_000 && !viewedCompletion(task))
    .sort((a, b) => ended(b) - ended(a))[0];
  if (latest) return { state: 'completed', value: '✓', hint: [t('完成'), latest.project].filter(Boolean).join(' · ') };
  const stale = errors[0];
  if (stale) return { state: 'error', value: '!', hint: [t('可能已中断'), stale.project].filter(Boolean).join(' · ') };
  return { state: 'idle', value: 0, hint: t('没有任务') };
}

export function TaskReadout({ head, preview, hidden }) {
  const { data } = useAiTasks(false);
  const ref = useRef(null);
  const { state, value, unit, hint } = preview
    ? { state: 'needs_user', value: 1, hint: t('等你批准') }
    : deckTaskState(data, Date.now());
  useVisibleAiTaskClock(ref, !hidden && state === 'running', 60_000);
  return <span className="deck-live" ref={ref} data-live="ai_tasks" data-task={state} data-preview={preview || undefined}>
    {head}
    <strong className="deck-live-value numeric">{value}{unit && <small>{unit}</small>}</strong>
    <span className="deck-live-hint" title={hint}>{hint}</span>
  </span>;
}

const taskId = task => task.id.slice('codex:host:'.length);

// Mounted on tap, including in standalone Deck. Never read an AI snapshot or
// probe device permissions just because a key is visible.
export function DeckTaskSheets({ hostName, offline, onClose }) {
  const resource = useAiTasks(false);
  const { data } = resource;
  const tasks = visibleAiTasks(data);
  const [direct] = useState(() => {
    const waiting = tasks.filter(needsUser);
    return waiting.length === 1 && waiting[0].managed ? waiting[0].id : null;
  });
  const [selected, setSelected] = useState(null);
  const { access, revoke } = useCodexAccess(tasks.some(task => task.managed) ? data : null, offline, true, null);
  const target = direct && tasks.find(task => task.id === direct && task.managed);
  const title = t('AI 任务');
  if (target && codexEnabled(data) && !access) return <Modal id="deck-task-loading" title={title} onClose={onClose}>
    <p role="status">{t('正在读取…')}</p>
  </Modal>;
  const allowed = access?.allowed || access?.checking;
  const openTask = access?.allowed ? (event, task) => {
    event.currentTarget.focus({ preventScroll: true });
    setSelected(task);
  } : null;
  const task = selected || target;
  const sheet = allowed && task && <CodexSheet taskId={taskId(task)} access={access} revoke={revoke} tasks={tasks}
    hostName={hostName} onClose={selected ? () => setSelected(null) : onClose} />;
  if (target && sheet) return sheet;
  const offlineDevices = new Set(data?.devices?.filter(device => !device.online).map(device => device.device_id));
  return <>
    <AiTasksDetail title={title} covered={!!sheet} resource={data ? resource : { data: { enabled: false, tasks: [] } }}
      offlineDevices={offlineDevices} openTask={openTask} onClose={onClose} />
    {sheet}
  </>;
}
