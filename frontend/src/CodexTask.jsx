import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import CodexChanges, { Diff } from './CodexChanges.jsx';
import { useViewedCompletion, useVisibleAiTaskClock } from './aiTasks.js';
import { AiTaskMonogram } from './AiTasksParts.jsx';
import { localizedDate, t } from './i18n/messages.js';
import { Button, Modal } from './ui.jsx';

const time = localizedDate({ hour: '2-digit', minute: '2-digit' });
const states = { starting: '正在启动…', running: '运行中', needs_user: '需要你', completed: '完成', interrupted: '已中断', error: '异常' };
const outcomes = { accepted: '已批准', accepted_session: '已批准本次任务', declined: '已拒绝', answered: '已回答', expired: '已过期' };
const changes = { add: '新增', update: '修改', delete: '删除' };
const steps = { running: '运行中', done: '完成', failed: '失败', declined: '已拒绝' };

function elapsed(start, end) {
  const seconds = Math.max(0, Math.floor((end - start) / 1000));
  return Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
}

function FilePath({ info, fallback }) {
  if (!info) return <bdi>{fallback}</bdi>;
  return <><bdi title={info.full}>{info.text}</bdi>
    {info.outside && <strong className="codex-outside"> ⚠ {t('在项目文件夹之外')}</strong>}</>;
}

function summary(item, fallback) {
  return item.paths?.length ? item.paths.map((info, index) =>
    <span key={index}>{index > 0 && ', '}<FilePath info={info} /></span>) : fallback;
}

function Progress({ task, finished }) {
  const activity = <>
    {task.steps.map(step => <div className="codex-step" key={step.id} data-status={step.status}>
      <strong><span className="sr-only">{t(steps[step.status])}</span>
        {step.status === 'done' ? '✓' : step.status === 'running' ? '●' : '×'}</strong>
      <span>{step.code === 'unsupported_request' ? t('已拒绝不支持的请求') : summary(step, step.text)}</span><small className="numeric muted">{elapsed(task.started_at, step.at)}</small>
    </div>)}
    {task.request && <div className="codex-step" data-status="waiting"><strong>●</strong>
      {task.request.kind === 'question' ? t('等待回答') : t('等待批准')}<small>{t('现在')}</small></div>}
  </>;
  return <aside className="codex-stack codex-progress">
    <section><h3>{t('你的要求')}</h3><p>{task.prompt}</p></section>
    {finished ? <details open={!task.changes?.files}>
      <summary>{t(task.steps.length === 1 ? '进度（1 步）' : '进度（{p1} 步）', { p1: task.steps.length })}</summary>
      {activity}
    </details> : <section><h3>{t('进度')}</h3>{activity}</section>}
    <section><h3>{t('处理记录')}</h3>
      {task.history.map((item, index) => <p key={index}>{time.format(item.at)} · <bdi>{item.device_name}</bdi> · {t(outcomes[item.outcome])} {summary(item, item.label)}</p>)}
      <small className="muted">{t('在任何一台设备上处理后，其他设备会马上更新，以最先的回答为准。')}</small>
    </section>
  </aside>;
}

function FileChange({ file, first }) {
  const [open, setOpen] = useState(first);
  return <details open={open} onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{t(changes[file.change])} · <FilePath info={file.path_info} fallback={file.path} /> <span className="ai-task-collecting">+{file.added}</span> −{file.removed}
      {file.move_path && <div>{t('移动到')} <FilePath info={file.move_info} fallback={file.move_path} /></div>}
    </summary>
    {open && <Diff diff={file.diff} />}
  </details>;
}

function RequestContent({ task, hostName, answers, setAnswers, busy, title }) {
  const req = task.request;
  function answer(index, value) {
    setAnswers(previous => ({ ...previous, [index]: value }));
  }
  return <section className="codex-stack codex-request">
    <h3>{title}</h3>
    {task.pending_count > 1 && <strong>{t('还有 {p1} 个请求', { p1: task.pending_count - 1 })}</strong>}
    {req.has_escapes && <strong role="alert">{t('包含不可见字符，已用 {p1} 标出', { p1: '\\uXXXX' })}</strong>}
    {req.write_stdin && <strong role="alert">{t('这是发给运行中命令的输入，只能拒绝。')}</strong>}
    {req.truncated && <strong role="alert">{t('内容过长，无法完整显示，只能拒绝。')}</strong>}
    {req.extra_access?.length > 0 && <div className="codex-extra"><strong>{t('额外请求的权限')}</strong>
      {req.extra_access.map((item, index) => {
        const folder = req.extra_folders?.[index];
        const label = (folder?.label ?? item).replace(/^(网络访问|本次会话可写入目录|读取|写入)(?= |$)/, key => t(key));
        return <p key={index}>{label}{folder && <> <FilePath info={folder.info} /></>}</p>;
      })}</div>}
    {req.cwd && <p className="muted"><bdi>{hostName || task.device_name}</bdi> · <FilePath info={req.cwd_info} fallback={req.cwd} /></p>}
    {req.inner_command && <><pre>{req.inner_command}</pre><strong>{t('实际运行的完整命令')}</strong></>}
    {req.kind === 'command' && <pre>{req.command ?? t('未提供命令内容。')}</pre>}
    {req.kind === 'file' && req.files.map((file, index) =>
      <FileChange key={index} file={file} first={index === 0} />)}
    {req.kind === 'question' && req.questions.map((question, index) =>
      <fieldset key={index} disabled={busy || req.truncated} className="codex-stack">
        <legend>{question.title}</legend>
        {question.description && <p>{question.description}</p>}
        {question.options.map((option, i) => <label key={i} className="codex-option">
          <input type="radio" name={'answer-' + index} checked={answers[index]?.option === i}
            onChange={() => answer(index, { option: i, text: option.id })} />
          <span>{option.label}{option.description && <small>{option.description}</small>}</span>
        </label>)}
        {question.allow_text && <textarea rows={2} maxLength={4000} autoComplete="off" spellCheck={false}
          placeholder={t('或者自己写回答')} aria-label={t('或者自己写回答')}
          value={answers[index]?.option == null ? answers[index]?.text ?? '' : ''}
          onChange={event => answer(index, { text: event.target.value })} />}
      </fieldset>)}
    {req.reason && <p>{t('Codex 给的原因：{p1}', { p1: req.reason })}</p>}
  </section>;
}

function requestTitle(req) {
  if (req.kind === 'file') return t('Codex 想改 {p1} 个文件', { p1: req.files.length });
  return req.kind === 'question' ? t('Codex 有个问题') : t('Codex 想运行这条命令');
}

// Keyed by the opaque request id. A replacement starts disabled on its very first render.
function Review({ task, hostName, busy, submitting, respond, stop, active, conflict, error, retry, onChangesFailure }) {
  const req = task.request;
  const [ready, setReady] = useState(false);
  const [answers, setAnswers] = useState({});
  const scroll = useRef(null);
  useLayoutEffect(() => {
    scroll.current.closest('dialog').scrollTop = 0;
    if (!req) return;
    const timer = setTimeout(() => setReady(true), 600);
    return () => clearTimeout(timer);
  }, [req?.id]);
  const disabled = !ready || busy;
  const decisions = (req?.decisions ?? []).filter(value => value === 'decline' ||
    (!req.truncated && (value === 'accept' || value === 'acceptForSession')));
  const labels = {
    accept: req?.kind === 'file' ? t('批准改动') : t('批准这一次'),
    acceptForSession: t('本次任务内都批准'), decline: t('拒绝'),
  };
  const response = req?.questions?.map((_, index) => answers[index]?.text) ?? [];
  const [phone, setPhone] = useState(() => window.matchMedia?.('(max-width: 620px)').matches);
  useEffect(() => {
    const query = window.matchMedia?.('(max-width: 620px)');
    const update = () => setPhone(query.matches);
    query?.addEventListener?.('change', update);
    return () => query?.removeEventListener?.('change', update);
  }, []);
  const footer = active && <footer className="codex-footer">
    <div className="codex-actions">
      {req?.kind === 'question' && !req.truncated && <Button className="primary-button"
        disabled={disabled || !response.length || response.some(text => !text?.trim())}
        onClick={() => respond({ answers: response })}>{t('发送回答')}</Button>}
      {decisions.map(decision => <Button key={decision} disabled={disabled} data-decision={decision}
        className={decision === 'accept' ? 'primary-button' : ''}
        onClick={() => respond({ decision })}>{labels[decision]}</Button>)}
    </div>
    {decisions.includes('decline') && <small className="muted">{t('“拒绝”后 Codex 会继续，换别的做法。要停下整个任务，用“中断”。')}</small>}
    <Button className="codex-stop" disabled={submitting} onClick={stop}>{t('中断任务')}</Button>
  </footer>;
  const finished = !active && !req;
  return <div className="codex-review" data-finished={finished || undefined}>
    <div className="codex-scroll" ref={scroll}>
      {!finished && <Progress task={task} />}
      <div className="codex-stack codex-main">
        {conflict && <strong role="status">{t('已在其他设备处理')}</strong>}
        {error && <p role="alert">{error} {retry && <Button onClick={retry}>{t('重试')}</Button>}</p>}
        {req ? <RequestContent hostName={hostName} task={task} title={requestTitle(req)} answers={answers} setAnswers={setAnswers} busy={busy} />
          : <section><h3>{task.state === 'completed' ? t('任务结果') : t(states[task.state])}</h3>
            {task.error && <p role="alert">{t('任务出错（{p1}）', { p1: task.error })}</p>}
            {task.result && <p>{task.result}</p>}</section>}
        {!phone && req && footer}
      </div>
      {(task.changes?.files > 0 || task.changes?.commands > 0) &&
        <CodexChanges key={task.id} task={task} active={active} phone={phone} onFailure={onChangesFailure} />}
      {finished && <Progress task={task} finished />}
    </div>
    {phone && footer}
  </div>;
}

export default function CodexTask({ task, hostName, busy, submitting, interrupt, onClose, ...props }) {
  useViewedCompletion(task, task.status_id ?? 'codex:host:' + task.id);
  const [confirming, setConfirming] = useState(false);
  const active = ['starting', 'running', 'needs_user'].includes(task.state);
  const clock = useRef(null);
  const now = useVisibleAiTaskClock(clock, active);
  const stop = () => setConfirming(true);
  const title = <span ref={clock} className="ai-tasks-dialog-heading"><AiTaskMonogram tool="codex" />
    <span><bdi>{task.title}</bdi><small>{[t('从 Vitals 启动'), hostName || task.device_name, task.project,
      t('已用 {p1}', { p1: elapsed(task.started_at, task.ended_at ?? now) })].filter(Boolean).join(' · ')}</small></span>
  </span>;
  return <>
    <Modal id="codex-task" className="detail-dialog ai-tasks-dialog codex-dialog codex-task" focusBodyOnOpen
      title={title} dismissDisabled={submitting} onClose={onClose} headerActions={active && <Button disabled={submitting} className="codex-stop" onClick={stop}>{t('中断')}</Button>}>
      <div role="status" aria-live="polite" aria-atomic="true" className="sr-only">
        {task.request && <span key={task.request.id}>{requestTitle(task.request)}</span>}
      </div>
      <Review hostName={hostName} key={task.request?.id ?? null} task={task} busy={busy} submitting={submitting} active={active} stop={stop} {...props} />
    </Modal>
    {confirming && active && <Modal id="codex-stop" className="detail-dialog codex-dialog" focusBodyOnOpen
      title={t('中断任务？')} onClose={() => setConfirming(false)}>
      <p>{t('这会停止整个任务，已经做出的改动会保留。')}</p>
      <div className="codex-actions"><Button onClick={() => setConfirming(false)}>{t('取消')}</Button>
        <Button className="codex-stop" disabled={submitting} onClick={() => { setConfirming(false); interrupt(); }}>{t('确认中断')}</Button>
      </div>
    </Modal>}
  </>;
}
