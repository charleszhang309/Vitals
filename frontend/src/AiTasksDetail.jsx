import { useRef, useState } from 'react';
import { useIsPresent } from 'framer-motion';
import { Modal, Segmented } from './ui.jsx';
import { localizedDate, t } from './i18n/messages.js';
import {
  aiTaskClientLabel, aiTaskDetailLabel, aiTaskStateLabel, aiTaskTitle, aiTaskToolLabel,
  formatAiTaskElapsed, groupAiTasks, isActiveAiTask, taskStates, useVisibleAiTaskClock,
} from './aiTasks.js';
import './aiTasks.css';

const tools = [
  { value: '', get label() { return t('全部'); } },
  { value: 'codex', get label() { return aiTaskToolLabel('codex'); } },
  { value: 'claude_code', get label() { return aiTaskToolLabel('claude_code'); } },
];
const activityTime = localizedDate({ month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });

export function AiTasksEmpty({ resource: { data, failed }, filtered = false }) {
  let message = t('正在读取…');
  if (failed) message = t('暂时无法读取 AI 任务');
  else if (data?.enabled === false) message = t('AI 任务状态未开启。请在主机的「设置 → 主机配置」中开启。');
  else if (data) message = filtered ? t('没有符合筛选条件的 AI 任务') : t('最近没有 AI 任务');
  return <p className="widget-muted" role="status">{message}</p>;
}

function DetailRow({ task, now, offline }) {
  const elapsed = formatAiTaskElapsed(task, now);
  const detail = aiTaskDetailLabel(task.detail);
  const inferred = task.confidence === 'inferred';
  const inferenceHint = task.tool === 'codex'
    ? t('此状态由活动记录推断。Codex 不记录等待批准的状态。')
    : t('此状态由活动记录推断。');
  return <li className="ai-task-detail-row" data-state={task.state}>
    <div className="ai-task-detail-title">
      <strong><bdi>{aiTaskTitle(task)}</bdi></strong>
      <div className="ai-task-status">
        <span className="ai-task-pill" data-state={task.state}>{aiTaskStateLabel(task.state)}</span>
        {detail && <span className="widget-muted">{detail}</span>}
        {inferred && <span className="ai-task-inferred" title={inferenceHint}>
          {t('推断')}<span className="sr-only"> · {inferenceHint}</span>
        </span>}
      </div>
    </div>
    <p className="widget-muted ai-task-detail-meta">{[aiTaskToolLabel(task.tool), aiTaskClientLabel(task.client),
      task.device_name, task.project, offline && t('设备离线')].filter(Boolean)
      .map((value, index) => <bdi key={index}>{value}</bdi>)}</p>
    <div className="ai-task-detail-times widget-muted numeric">
      {elapsed && <span>{t('耗时 {p1}', { p1: elapsed })}</span>}
      <span>{t('最近活动 {p1}', { p1: activityTime.format(task.last_activity_at) })}</span>
    </div>
  </li>;
}

export default function AiTasksDetail({ title, resource, offlineDevices, onClose }) {
  const { data } = resource;
  const present = useIsPresent();
  const content = useRef(null);
  const [tool, setTool] = useState('');
  const [device, setDevice] = useState('');
  const tasks = data?.enabled ? data.tasks : [];
  const devices = data?.devices ?? [];
  const rows = tasks.filter((task) => (!tool || task.tool === tool) && (!device || task.device_id === device));
  const groups = groupAiTasks(rows);
  const now = useVisibleAiTaskClock(content, present && rows.some(isActiveAiTask));
  return <Modal id="overview-ai-tasks" title={title} className="detail-dialog overview-dialog ai-tasks-dialog" focusBodyOnOpen onClose={onClose}>
    <div className="ai-tasks-detail-content" ref={content}>
      {data?.enabled && <div className="ai-tasks-filters">
        <Segmented label={t('任务工具')} options={tools} value={tool} onChange={setTool} />
        <label className="ai-tasks-device-filter">
          {t('设备')}
          <select value={device} onChange={({ target }) => setDevice(target.value)}>
            <option value="">{t('全部设备')}</option>
            {devices.map(({ device_id, device_name }) => <option key={device_id} value={device_id}>{device_name}</option>)}
            {device && !devices.some(({ device_id }) => device_id === device) && <option value={device}>{t('所选设备')}</option>}
          </select>
        </label>
      </div>}
      {rows.length ? taskStates.map((state) => groups[state].length > 0 && <section key={state} className="ai-task-group">
        <h3>{t('{p1} · {p2}', { p1: aiTaskStateLabel(state), p2: groups[state].length })}</h3>
        <ul className="ai-task-list">{groups[state].map((task) => <DetailRow key={task.id} task={task} now={now}
          offline={offlineDevices.has(task.device_id)} />)}</ul>
      </section>) : <AiTasksEmpty resource={resource} filtered={Boolean(tool || device)} />}
    </div>
  </Modal>;
}
