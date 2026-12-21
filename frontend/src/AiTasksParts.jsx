import { useSyncExternalStore } from 'react';
import { t } from './i18n/messages.js';
import { aiTaskDetailLabel, aiTaskStateLabel, aiTaskToolLabel, formatAiTaskClock } from './aiTasks.js';

const motionQuery = '(prefers-reduced-motion: reduce)';
function subscribeMotion(listener) {
  const media = window.matchMedia?.(motionQuery);
  media?.addEventListener?.('change', listener);
  return () => media?.removeEventListener?.('change', listener);
}

export function AiTaskMonogram({ tool }) {
  const label = aiTaskToolLabel(tool);
  return <span className="ai-task-monogram" data-tool={tool} title={label} aria-label={label}>
    {tool === 'codex' ? 'Cx' : 'CC'}
  </span>;
}

export function AiTaskMetadata({ meta, offline }) {
  return <span className="ai-task-meta">
    <bdi className="widget-muted widget-truncate" title={meta}>{meta}</bdi>
    {offline && <span className="ai-task-offline">{t('设备离线')}</span>}
  </span>;
}

function LiveDot() {
  const reduced = useSyncExternalStore(subscribeMotion, () => Boolean(window.matchMedia?.(motionQuery).matches));
  return <span className={`ai-task-live-dot${reduced ? '' : ' ai-task-pulse'}`} aria-hidden="true" />;
}

export function AiTaskLiveStatus({ task, now, preview = false }) {
  const elapsed = formatAiTaskClock(task, now);
  const label = aiTaskDetailLabel(task.detail) || aiTaskStateLabel(task.state);
  if (task.detail === 'quiet') return <span className="ai-task-live-status ai-task-quiet numeric" data-state="running">
    <span>{label}</span>
    {!preview && elapsed && <span>{elapsed}</span>}
  </span>;
  return <span className="ai-task-live-status numeric" data-state="running" title={label}>
    <LiveDot />
    <span className="sr-only">{label} </span>{elapsed || aiTaskStateLabel(task.state)}
  </span>;
}

export function AiTaskCounts({ groups, ended = false }) {
  const items = [
    ['needs_user', groups.needs_user.length, t('需要你')],
    ['running', groups.running.length, t('运行中')],
    ['completed', groups.completed.length + (ended ? groups.error.length : 0), ended ? t('已结束') : t('完成')],
  ];
  return <dl className="ai-task-counts">{items.map(([state, count, label]) => <div key={state} data-state={state}>
    <dt>{label}</dt><dd className="numeric">{count}</dd>
  </div>)}</dl>;
}

