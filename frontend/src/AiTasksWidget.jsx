import { useContext, useRef } from 'react';
import { AnimatePresence } from 'framer-motion';
import { DetailLink } from './ui.jsx';
import { DeviceDot } from './RemoteDevice.jsx';
import { SettingsSessionContext } from './SettingsForm.jsx';
import { t } from './i18n/messages.js';
import {
  aiTaskClientLabel, aiTaskDetailLabel, aiTaskStateLabel, aiTaskTitle,
  formatAiTaskAge, groupAiTasks, isActiveAiTask, taskStates, useAiTasks, useVisibleAiTaskClock,
} from './aiTasks.js';
import AiTasksDetail, { AiTasksEmpty } from './AiTasksDetail.jsx';
import { AiTaskCounts, AiTaskLiveStatus, AiTaskMetadata, AiTaskMonogram } from './AiTasksParts.jsx';
import './aiTasks.css';

function PreviewRow({ task, now, offline, wide }) {
  const title = aiTaskTitle(task);
  const meta = [task.device_name, task.project, wide && aiTaskClientLabel(task.client)]
    .filter(Boolean).join(' · ');
  const label = task.state === 'completed'
    ? t('✓ {p1}', { p1: formatAiTaskAge(task.ended_at ?? task.last_activity_at, now) })
    : aiTaskDetailLabel(task.detail) || aiTaskStateLabel(task.state);
  return <li className="ai-task-preview-row" data-state={task.state}>
    <AiTaskMonogram tool={task.tool} />
    <div className="ai-task-row-copy">
      <bdi className="ai-task-row-title widget-truncate" title={title}>{title}</bdi>
      <AiTaskMetadata meta={meta} offline={offline} />
    </div>
    {task.state === 'running' ? <AiTaskLiveStatus task={task} now={now} preview />
      : <span className="ai-task-preview-status" data-state={task.state} title={label}>{label}</span>}
  </li>;
}

function CollectionStatus({ devices }) {
  return <ul className="ai-task-collection-status" aria-label={t('设备采集状态')}>
    {devices.map(({ device_id, device_name, online, collecting }) => {
      const status = !online ? t('离线') : collecting ? t('采集中') : t('未采集');
      const label = `${device_name} · ${status}`;
      return <li key={device_id}>
        <DeviceDot online={online && collecting} />
        <bdi className="widget-truncate" title={label}>{label}</bdi>
      </li>;
    })}
  </ul>;
}

export default function AiTasksWidget({ title, Icon, tone, wide, detailOpen, onOpen, onClose, onOpenSettings }) {
  const resource = useAiTasks(true, true);
  const { data } = resource;
  const hostSession = useContext(SettingsSessionContext)?.host_session === true;
  const ref = useRef(null);
  const offlineDevices = new Set(data?.devices.filter(({ online }) => !online).map(({ device_id }) => device_id));
  const groups = groupAiTasks(data?.enabled ? data.tasks : []);
  const rows = taskStates.flatMap((state) => groups[state]).slice(0, 3);
  const needsUser = groups.needs_user.length;
  const now = useVisibleAiTaskClock(ref, !detailOpen && rows.some(isActiveAiTask));
  const showWide = wide && data?.enabled;
  return <>
    <section ref={ref} className={`surface detail-tile overview-widget tone-${tone} ai-tasks-widget`} data-widget="ai-tasks"
      data-width={wide ? 'wide' : 'standard'} data-expanded={showWide || undefined}
      data-needs-user={needsUser > 0 || undefined} data-disabled={data?.enabled === false || undefined}>
      <header>
        <span className="metric-icon"><Icon size={18} aria-hidden="true" /></span>
        <h2>{title}</h2>
        {needsUser > 0 ? <span className="ai-task-attention-pill numeric">{t('{p1} 项需要你', { p1: needsUser })}</span>
          : groups.running.length > 0 && <span className="ai-tasks-summary widget-muted numeric">{t('运行中 {p1}', { p1: groups.running.length })}</span>}
      </header>
      {showWide && <div className="ai-tasks-wide-summary">
        <AiTaskCounts groups={groups} />
        <CollectionStatus devices={data.devices} />
      </div>}
      <div className="widget-content">
        {rows.length ? <ul className="ai-task-list">{rows.map((task) => <PreviewRow key={task.id} task={task} now={now}
          wide={showWide} offline={offlineDevices.has(task.device_id)} />)}</ul>
          : <AiTasksEmpty resource={resource} hostSession={hostSession} onOpenSettings={onOpenSettings} />}
      </div>
      <DetailLink title={title} onClick={onOpen} />
    </section>
    <AnimatePresence>
      {detailOpen && <AiTasksDetail key="ai-tasks-detail" title={title} Icon={Icon} resource={resource}
        offlineDevices={offlineDevices} hostSession={hostSession} onOpenSettings={onOpenSettings} onClose={onClose} />}
    </AnimatePresence>
  </>;
}
