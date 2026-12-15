import { useRef } from 'react';
import { AnimatePresence } from 'framer-motion';
import { DetailLink } from './ui.jsx';
import { t } from './i18n/messages.js';
import {
  aiTaskDetailLabel, aiTaskStateLabel, aiTaskTitle, aiTaskToolLabel,
  formatAiTaskAge, formatAiTaskElapsed, groupAiTasks, isActiveAiTask, taskStates, useAiTasks,
  useVisibleAiTaskClock,
} from './aiTasks.js';
import AiTasksDetail, { AiTasksEmpty } from './AiTasksDetail.jsx';
import './aiTasks.css';

function PreviewRow({ task, now, offline }) {
  const completed = task.state === 'completed';
  const detail = aiTaskDetailLabel(task.detail);
  const label = completed ? t('完成 · {p1}', { p1: formatAiTaskAge(task.ended_at ?? task.last_activity_at, now) })
    : detail || aiTaskStateLabel(task.state);
  const text = [task.device_name, aiTaskToolLabel(task.tool), task.project, !completed && formatAiTaskElapsed(task, now)]
    .filter(Boolean).join(' · ');
  const title = aiTaskTitle(task);
  return <li className="ai-task-preview-row" data-state={task.state}>
    <div className="ai-task-preview-main">
      <span className="ai-task-pill widget-truncate" data-state={task.state} title={label}
        data-inferred={task.confidence === 'inferred' || undefined}>{label}</span>
      <bdi className="widget-truncate" title={title}>{title}</bdi>
    </div>
    <div className="ai-task-preview-meta widget-muted">
      <bdi className="widget-truncate" title={text}>{text}</bdi>
      {offline && <span className="ai-task-offline">{t('设备离线')}</span>}
    </div>
  </li>;
}

export default function AiTasksWidget({ title, Icon, tone, wide, detailOpen, onOpen, onClose }) {
  const resource = useAiTasks(true, true);
  const { data } = resource;
  const ref = useRef(null);
  const offlineDevices = new Set(data?.devices.filter(({ online }) => !online).map(({ device_id }) => device_id));
  const groups = groupAiTasks(data?.enabled ? data.tasks : []);
  const rows = taskStates.flatMap((state) => groups[state]).slice(0, 3);
  const needsUser = groups.needs_user.length;
  const now = useVisibleAiTaskClock(ref, !detailOpen && rows.some((task) => isActiveAiTask(task) || task.state === 'completed'));
  return <>
    <section ref={ref} className={`surface detail-tile overview-widget tone-${tone} ai-tasks-widget`} data-widget="ai-tasks"
      data-width={wide ? 'wide' : 'standard'} data-needs-user={needsUser > 0 || undefined}>
      <header>
        <span className="metric-icon"><Icon size={18} aria-hidden="true" /></span>
        <div className="ai-tasks-heading">
          <h2>{title}</h2>
          {data?.enabled && <p className="ai-tasks-summary widget-muted numeric">
            {t('需要你 {p1} · 运行中 {p2}', { p1: needsUser, p2: groups.running.length })}
          </p>}
        </div>
      </header>
      <div className="widget-content">
        {rows.length ? <ul className="ai-task-list">{rows.map((task) => <PreviewRow key={task.id} task={task} now={now}
          offline={offlineDevices.has(task.device_id)} />)}</ul>
          : <AiTasksEmpty resource={resource} />}
      </div>
      <DetailLink title={title} onClick={onOpen} />
    </section>
    <AnimatePresence>
      {detailOpen && <AiTasksDetail key="ai-tasks-detail" title={title} resource={resource}
        offlineDevices={offlineDevices} onClose={onClose} />}
    </AnimatePresence>
  </>;
}
