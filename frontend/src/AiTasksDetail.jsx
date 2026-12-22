import { useRef, useState } from 'react';
import { useIsPresent } from 'framer-motion';
import { Bot } from 'lucide-react';
import { Button, Modal, Segmented } from './ui.jsx';
import { DeviceDot } from './RemoteDevice.jsx';
import { localizedDate, t } from './i18n/messages.js';
import {
  aiTaskClientLabel, aiTaskDetailLabel, aiTaskStateLabel, aiTaskTimelineTracks, aiTaskTitle, aiTaskToolLabel, useViewedCompletion,
  formatAiTaskActivity, formatAiTaskAge, formatAiTaskElapsed, groupAiTasks, isActiveAiTask, taskStates, useVisibleAiTaskClock, visibleAiTasks,
} from './aiTasks.js';
import { AiTaskCounts, AiTaskLiveStatus, AiTaskMetadata, AiTaskMonogram } from './AiTasksParts.jsx';
import './aiTasks.css';

const tools = [
  { value: '', get label() { return t('全部'); } },
  { value: 'codex', get label() { return aiTaskToolLabel('codex'); } },
  { value: 'claude_code', get label() { return aiTaskToolLabel('claude_code'); } },
];
const timelineTime = localizedDate({ hour: '2-digit', minute: '2-digit' });
const timelineDate = localizedDate({ month: 'numeric', day: 'numeric' });

export function AiTasksEmpty({ canStart, resource: { data, failed }, filtered = false, hostSession = false, onOpenSettings }) {
  if (canStart && !data?.enabled) return <p className="widget-muted">{t('最近没有 AI 任务')}</p>;
  if (!failed && data?.enabled === false && hostSession) return <div className="ai-tasks-off-state">
    <strong>{t('看看 Codex 和 Claude Code 在忙什么')}</strong>
    <p className="widget-muted">{t('只读取会话记录，标题只保存在内存里。默认关闭。')}</p>
    {onOpenSettings ? <Button className="primary-button ai-tasks-enable" onClick={() => onOpenSettings('ai')}>
      {t('开启 AI 任务状态')}
    </Button> : <p className="widget-muted">{t('在主机的设置 → AI 助手中开启')}</p>}
  </div>;
  let message = t('正在读取…');
  if (failed) message = t('暂时无法读取 AI 任务');
  else if (data?.enabled === false) message = t('在主机的设置 → AI 助手中开启');
  else if (data) message = filtered ? t('没有符合筛选条件的 AI 任务')
    : t('最近 {p1} 小时没有 AI 任务', { p1: data.retention_hours });
  return <p className="widget-muted" role="status">{message}</p>;
}

function inferenceHint(task) {
  return task.tool === 'codex'
    ? t('此状态由活动记录推断。Codex 不记录等待批准的状态。')
    : t('此状态由活动记录推断。');
}

function InferredChip({ task, now }) {
  const hint = inferenceHint(task);
  const minutes = Math.max(0, Math.floor((now - task.last_activity_at) / 60_000));
  return <span className="ai-task-inferred" title={hint}>
    {t('推断 · {p1} 分钟无动静', { p1: minutes })}<span className="sr-only"> · {hint}</span>
  </span>;
}

function DetailRow({ openTask, task, now, offline, covered }) {
  const row = useRef(null);
  useViewedCompletion(task, !covered && task.id, row);
  const needsUser = task.state === 'needs_user';
  const running = task.state === 'running';
  const ended = !needsUser && !running;
  const elapsed = formatAiTaskElapsed(task, now);
  const title = aiTaskTitle(task);
  const tool = aiTaskToolLabel(task.tool);
  const client = aiTaskClientLabel(task.client);
  const label = aiTaskDetailLabel(task.detail) || aiTaskStateLabel(task.state);
  const meta = [!ended && `${tool} · ${client}`, task.device_name, task.project,
    running && formatAiTaskActivity(task.last_activity_at, now),
    needsUser && elapsed && t('已用 {p1}', { p1: elapsed })].filter(Boolean).join(' · ');
  const inferred = task.confidence === 'inferred';
  return <li ref={row} className="ai-task-detail-row" data-state={task.state}>
    {task.managed && openTask && <button type="button" className="detail-link" aria-haspopup="dialog"
      aria-label={t('查看{p1}详情', { p1: title })} onClick={event => openTask(event, task)} />}
    <AiTaskMonogram tool={task.tool} />
    <div className="ai-task-row-copy">
      <bdi className="ai-task-row-title widget-truncate" title={title}>{title}</bdi>
      <AiTaskMetadata meta={meta} offline={offline} />
      {inferred && !needsUser && <span className="sr-only">{inferenceHint(task)}</span>}
    </div>
    {needsUser && <>
      <div className="ai-task-attention-status" data-state={task.state}>
        <strong>{label}</strong>
        {inferred && <InferredChip task={task} now={now} />}
      </div>
      <p className="ai-task-attention-help">{task.managed
        ? openTask ? t('查看请求') : t('请在主机或已允许的设备上处理。')
        : t('在 {p1} 上的 {p2} 里批准或回复后，这里会自动更新。', { p1: task.device_name, p2: tool })}</p>
    </>}
    {running && <AiTaskLiveStatus task={task} now={now} />}
    {ended && <>
      <span className="ai-task-ended-reason numeric" data-state={task.state} title={inferred ? inferenceHint(task) : undefined}>
        {task.state === 'error' ? label : elapsed && t('用时 {p1}', { p1: elapsed })}
      </span>
      <span className="ai-task-ended-age numeric" data-state={task.state}>{formatAiTaskAge(task.ended_at ?? task.last_activity_at, now)}</span>
    </>}
  </li>;
}

function Timeline({ tasks, devices, retention, now }) {
  const ticks = Array.from({ length: 5 }, (_, index) => now - retention * 3_600_000 * (4 - index) / 4);
  const showDates = retention > 24 && new Date(ticks[0]).toDateString() !== new Date(now).toDateString();
  return <section className="ai-task-timeline" aria-labelledby="ai-task-timeline-title">
    <div className="ai-task-timeline-header">
      <h3 id="ai-task-timeline-title">{t('最近 {p1} 小时', { p1: retention })}</h3>
      <p className="widget-muted">{t('每条是一轮对话，从开始到结束')}</p>
    </div>
    <ul className="ai-task-timeline-lanes" role="list">
      {devices.map(({ device_id, device_name }) => <li key={device_id} className="ai-task-timeline-lane" data-device={device_id}>
        <bdi className="widget-truncate" title={device_name}>{device_name}</bdi>
        <div className="ai-task-timeline-tracks">
          {aiTaskTimelineTracks(tasks.filter(task => task.device_id === device_id), now, retention).map((track, index) =>
            <div key={index} className="ai-task-timeline-track">
              {track.map(({ task, position, overflow }) => {
                const duration = formatAiTaskElapsed(task, now);
                const label = [aiTaskTitle(task), aiTaskStateLabel(task.state), aiTaskDetailLabel(task.detail), duration].filter(Boolean).join(' · ');
                return <span key={task.id} className="ai-task-timeline-bar" data-state={task.state} title={label}
                  data-overflow={overflow || undefined} style={{ '--ai-bar-left': `${position.left}%`, width: `${position.width}%` }}>
                  <span className="sr-only">{label}</span>
                </span>;
              })}
            </div>)}
        </div>
      </li>)}
    </ul>
    <div className="ai-task-timeline-axis numeric" aria-hidden="true">
      {ticks.map((tick, index) => <span key={index}>
        {showDates && <span>{timelineDate.format(tick)}</span>}
        {index === 4 ? t('现在') : timelineTime.format(tick)}
      </span>)}
    </div>
    <div className="ai-task-timeline-legend">{taskStates.map(state => <span key={state}>
      <i data-state={state} aria-hidden="true" />{state === 'error' ? t('中断 / 出错') : aiTaskStateLabel(state)}
    </span>)}</div>
  </section>;
}

function TaskGroup({ openTask, state, title, tasks, now, offlineDevices, covered, children }) {
  if (!tasks.length) return null;
  return <section className="ai-task-group" data-group={state}>
    <h3>{title}</h3>
    <ul className="ai-task-list">{tasks.map(task => <DetailRow openTask={openTask} key={task.id} task={task} now={now}
      covered={covered} offline={offlineDevices.has(task.device_id)} />)}</ul>
    {children}
  </section>;
}

export default function AiTasksDetail({ openTask, title, Icon = Bot, resource, offlineDevices = new Set(), hostSession, onOpenSettings, onClose, covered }) {
  const { data } = resource;
  const present = useIsPresent();
  const content = useRef(null);
  const [tool, setTool] = useState('');
  const [device, setDevice] = useState('');
  const [showAllEnded, setShowAllEnded] = useState(false);
  const tasks = visibleAiTasks(data);
  const deviceMap = new Map((data?.devices ?? []).map(item => [item.device_id, item]));
  for (const task of tasks) {
    if (!deviceMap.has(task.device_id)) deviceMap.set(task.device_id, { device_id: task.device_id, device_name: task.device_name, online: false });
  }
  const devices = [...deviceMap.values()];
  const selectedDevice = deviceMap.has(device) ? device : '';
  const rows = tasks.filter(task => (!tool || task.tool === tool) && (!selectedDevice || task.device_id === selectedDevice));
  const groups = groupAiTasks(rows);
  const ended = [...groups.error, ...groups.completed];
  const now = useVisibleAiTaskClock(content, present && rows.some(isActiveAiTask));
  const retention = data?.retention_hours;
  const summary = data?.enabled && t('需要你 {p1} · 运行中 {p2} · 最近 {p3} 小时结束 {p4}', {
    p1: groups.needs_user.length, p2: groups.running.length, p3: retention, p4: ended.length,
  });
  const heading = <span className="ai-tasks-dialog-heading">
    <span className="metric-icon" aria-hidden="true"><Icon size={20} /></span>
    <span>{title}{summary && <span id="ai-tasks-dialog-summary" className="ai-tasks-dialog-summary" aria-hidden="true">{summary}</span>}</span>
  </span>;
  function changeTool(value) { setTool(value); setShowAllEnded(false); }
  function changeDevice(value) { setDevice(value); setShowAllEnded(false); }
  return <Modal id="overview-ai-tasks" title={heading} describedBy={summary ? 'ai-tasks-dialog-summary' : undefined}
    className="detail-dialog overview-dialog ai-tasks-dialog" focusBodyOnOpen onClose={onClose}>
    <div className="ai-tasks-detail-content" ref={content}>
      {data?.enabled && <>
        <AiTaskCounts groups={groups} ended />
        <div className="ai-tasks-filters">
          <Segmented label={t('任务工具')} options={tools} value={tool} onChange={changeTool} />
          <div className="ai-tasks-device-chips" role="group" aria-label={t('设备')}>
            <button type="button" aria-pressed={!selectedDevice} onClick={() => changeDevice('')}>{t('全部设备')}</button>
            {devices.map(item => <button type="button" key={item.device_id} aria-pressed={selectedDevice === item.device_id}
              onClick={() => changeDevice(item.device_id)}>
              <DeviceDot online={item.online} /><bdi>{item.device_name}</bdi>
              <span className="sr-only"> · {item.online ? t('在线') : t('离线')}</span>
            </button>)}
          </div>
        </div>
        {devices.length > 0 && <Timeline tasks={rows} devices={devices.filter(item => !selectedDevice || item.device_id === selectedDevice)} retention={retention} now={now} />}
      </>}
      {rows.length ? <>
        <TaskGroup openTask={openTask} state="needs_user" title={t('{p1} · {p2}', { p1: t('需要你'), p2: groups.needs_user.length })}
          tasks={groups.needs_user} now={now} offlineDevices={offlineDevices} />
        <TaskGroup openTask={openTask} state="running" title={t('{p1} · {p2}', { p1: t('运行中'), p2: groups.running.length })}
          tasks={groups.running} now={now} offlineDevices={offlineDevices} />
        <TaskGroup openTask={openTask} state="ended" title={t('{p1} · {p2}', { p1: t('最近结束'), p2: ended.length })}
          tasks={showAllEnded ? ended : ended.slice(0, 5)} now={now} offlineDevices={offlineDevices} covered={covered || !present}>
          {!showAllEnded && ended.length > 5 && <Button className="quiet-button ai-task-show-more" onClick={() => setShowAllEnded(true)}>
            {t('显示另外 {p1} 条', { p1: ended.length - 5 })}
          </Button>}
        </TaskGroup>
      </> : <AiTasksEmpty canStart={!!openTask} resource={resource} filtered={Boolean(tool || selectedDevice)} hostSession={hostSession} onOpenSettings={onOpenSettings && ((category) => { onClose(); onOpenSettings(category); })} />}
    </div>
  </Modal>;
}
