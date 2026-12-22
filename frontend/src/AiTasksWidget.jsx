import { useContext, useRef, useState } from 'react';
import { AnimatePresence } from 'framer-motion';
import { Plus } from 'lucide-react';
import CodexSheet, { useCodexAccess } from './CodexSheet.jsx';
import { Button, IconButton, DetailLink } from './ui.jsx';
import { DeviceDot } from './RemoteDevice.jsx';
import { SettingsSessionContext } from './SettingsForm.jsx';
import { t } from './i18n/messages.js';
import {
  aiTaskClientLabel, aiTaskDetailLabel, aiTaskStateLabel, aiTaskTitle,
  formatAiTaskAge, groupAiTasks, isActiveAiTask, taskStates, useAiTasks, useVisibleAiTaskClock, visibleAiTasks,
} from './aiTasks.js';
import AiTasksDetail, { AiTasksEmpty } from './AiTasksDetail.jsx';
import { AiTaskCounts, AiTaskLiveStatus, AiTaskMetadata, AiTaskMonogram } from './AiTasksParts.jsx';
import './aiTasks.css';

function PreviewRow({ task, now, offline, wide, openTask }) {
  const title = aiTaskTitle(task);
  const view = openTask && task.managed && task.state === 'needs_user';
  const meta = [task.device_name, task.project, wide && aiTaskClientLabel(task.client),
    view && (task.detail === 'question' ? t('等待回答') : t('等待批准'))]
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
    {view ? <Button className="codex-view" aria-haspopup="dialog" onClick={event => openTask(event, task)}>{t('查看')}</Button>
      : task.state === 'running' ? <AiTaskLiveStatus task={task} now={now} preview />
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

export default function AiTasksWidget({ hostName, offline, onSheetChange, title, Icon, tone, wide, detailOpen, onOpen, onClose, onOpenSettings }) {
  const resource = useAiTasks(true, true);
  const { data } = resource;
  const session = useContext(SettingsSessionContext);
  const hostSession = session?.host_session === true;
  const ref = useRef(null);
  const offlineDevices = new Set(data?.devices.filter(({ online }) => !online).map(({ device_id }) => device_id));
  const [sheet, setSheet] = useState(null);
  const { access, revoke } = useCodexAccess(data, offline, detailOpen, sheet);
  const openTask = access?.allowed ? (event, task) => {
    event.currentTarget.focus({ preventScroll: true });
    onSheetChange?.(true);
    setSheet({ id: task?.id.slice('codex:host:'.length) });
  } : null;
  const groups = groupAiTasks(visibleAiTasks(data));
  const rows = taskStates.flatMap((state) => groups[state]).slice(0, 3);
  const needsUser = groups.needs_user.length;
  const now = useVisibleAiTaskClock(ref, !detailOpen && rows.some(isActiveAiTask));
  const showWide = wide && (data?.enabled || rows.length > 0);
  return <>
    <section ref={ref} className={`surface detail-tile overview-widget tone-${tone} ai-tasks-widget`} data-widget="ai-tasks"
      data-width={wide ? 'wide' : 'standard'} data-expanded={showWide || undefined}
      data-needs-user={needsUser > 0 || undefined} data-disabled={data?.enabled === false && !openTask && !rows.length || undefined}>
      <header>
        <span className="metric-icon"><Icon size={18} aria-hidden="true" /></span>
        <h2>{title}</h2>
        {needsUser > 0 ? <span className="ai-task-attention-pill numeric">{t('{p1} 项需要你', { p1: needsUser })}</span>
          : groups.running.length > 0 && <span className="ai-tasks-summary widget-muted numeric">{t('运行中 {p1}', { p1: groups.running.length })}</span>}
        {openTask && <IconButton className="codex-new" label={t('新 Codex 任务')} aria-haspopup="dialog" onClick={openTask}>
          <Plus size={18} aria-hidden="true" />
        </IconButton>}
      </header>
      {showWide && <div className="ai-tasks-wide-summary">
        <AiTaskCounts groups={groups} />
        <CollectionStatus devices={data.devices} />
      </div>}
      <div className="widget-content">
        {rows.length ? <ul className="ai-task-list">{rows.map((task) => <PreviewRow key={task.id} task={task} now={now}
          wide={showWide} openTask={openTask} offline={offlineDevices.has(task.device_id)} />)}</ul>
          : <AiTasksEmpty canStart={!!openTask} resource={resource} hostSession={hostSession} onOpenSettings={onOpenSettings} />}
      </div>
      <DetailLink title={title} onClick={onOpen} />
    </section>
    <AnimatePresence>
      {detailOpen && <AiTasksDetail openTask={openTask} covered={!!sheet} key="ai-tasks-detail" title={title} Icon={Icon} resource={resource}
        offlineDevices={offlineDevices} hostSession={hostSession} onOpenSettings={onOpenSettings} onClose={onClose} />}
    </AnimatePresence>
    {sheet && <CodexSheet taskId={sheet.id} tasks={data?.tasks} access={access} revoke={revoke}
      hostName={hostName} onClose={() => { setSheet(null); onSheetChange?.(false); }} />}
  </>;
}
