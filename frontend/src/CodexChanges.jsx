import { Fragment, memo, useEffect, useEffectEvent, useMemo, useRef, useState } from 'react';
import { ChevronRight, RefreshCw } from 'lucide-react';
import { request } from './api.js';
import { t } from './i18n/messages.js';
import { Button, IconButton, Segmented } from './ui.jsx';

const reasons = {
  not_a_repo: '项目文件夹不是 Git 仓库。',
  git_missing: '主机上找不到 Git。',
  unsafe_repo: 'Git 拒绝读取不受信任的仓库。',
  timeout: '读取 Git 超时。',
  failed: '无法读取项目改动。',
};
const kinds = { add: '已新增', delete: '已删除', rename: '已重命名' };
const pageSize = 180;
const busyDelays = [150, 300, 600];

// Only the opened file is parsed. Each hunk (including those in later turns)
// has its own pair of coordinates. A missing-newline marker consumes neither.
function diffRows(rounds) {
  const rows = [];
  for (const { round, diff } of rounds) {
    if (rounds.length > 1 || round > 1) rows.push({ round });
    let old, next;
    for (const [line] of diff.matchAll(/[^\n]*\n|[^\n]+$/g)) {
      const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (hunk) {
        old = Number(hunk[1]);
        next = Number(hunk[2]);
        rows.push({ hunk: next || old, text: line.slice(hunk[0].length) });
      } else {
        const sign = line[0];
        rows.push({ text: line, sign: sign === '+' || sign === '-' ? sign : '',
          left: old != null && (sign === '-' || sign === ' ') ? old++ : null,
          right: next != null && (sign === '+' || sign === ' ') ? next++ : null });
      }
    }
  }
  return rows;
}

function NumberedDiff({ rounds }) {
  const rows = useMemo(() => diffRows(rounds), [rounds]);
  const [page, setPage] = useState(0);
  const pages = Math.ceil(rows.length / pageSize);
  const code = useRef(null);
  if (!rows.length) return <p className="muted">{t('没有文本改动。')}</p>;
  function jump(index) {
    setPage(index);
    code.current.scrollTop = 0;
    code.current.focus({ preventScroll: true });
  }
  return <>
    <pre ref={code} className="codex-code" tabIndex={0} aria-label={t('改动')}>
      {rows.slice(page * pageSize, (page + 1) * pageSize).map(({ round, hunk, sign, text, left, right }, i) =>
        round != null ? <strong key={i}>{t('第 {p1} 轮', { p1: round })}</strong>
          : hunk != null ? <span key={i} className="codex-hunk">{t('第 {p1} 行附近', { p1: hunk })}{text}</span>
          : <span key={i} data-sign={sign}>
            <span aria-hidden="true">{left}</span><span aria-hidden="true">{right}</span>
            <span>{sign && <span className="sr-only">{sign === '+' ? t('新增行') : t('删除行')} </span>}{text}</span>
          </span>)}
    </pre>
    {pages > 1 && <div className="codex-change-bar">
      <Button disabled={!page} onClick={() => jump(page - 1)}>{t('上一页')}</Button>
      <span aria-live="polite">{page + 1} / {pages}</span>
      <Button disabled={page + 1 === pages} onClick={() => jump(page + 1)}>{t('下一页')}</Button>
    </div>}
  </>;
}

// Approval previews retain their compact grouped rendering and plain-text fallback.
export const Diff = memo(function Diff({ diff, rounds }) {
  if (rounds) return <NumberedDiff rounds={rounds} />;
  const groups = [];
  let start = 0;
  let sign;
  for (let i = 0; i < diff.length; i++) {
    if (i && diff[i - 1] !== '\n') continue;
    const next = '+-'.includes(diff[i]) ? diff[i] : '';
    if (next === sign) continue;
    if (i) groups.push(<span key={start} data-sign={sign}>{diff.slice(start, i)}</span>);
    if (groups.length === 1024) return <pre>{diff}</pre>;
    start = i;
    sign = next;
  }
  return <pre>{groups}<span data-sign={sign}>{diff.slice(start)}</span></pre>;
});

// Component-local only. A different task, access boundary or unmount drops
// the response and invalidates even a fetch that ignores cancellation.
function useChanges(path, version, onFailure, projectFile = false) {
  const [result, setResult] = useState(null);
  const fail = useEffectEvent(error => onFailure(error));
  useEffect(() => {
    setResult(null);
    if (!path) return;
    const controller = new AbortController();
    const { signal } = controller;
    let retryTimer;
    async function read(attempt = 0) {
      if (signal.aborted) return;
      try {
        const data = await request(path, { signal });
        if (!signal.aborted) setResult({ data, path, version });
      } catch (error) {
        if (signal.aborted) return;
        // Cancelling the previous file does not immediately release its Git worker.
        if (projectFile && error.status === 429 && attempt < busyDelays.length) {
          retryTimer = setTimeout(() => read(attempt + 1), busyDelays[attempt]);
          return;
        }
        const expiredFile = projectFile && error.status === 404 && error.detail === '找不到这项变更。';
        if (error.status === 403 || (error.status === 409 && error.detail === 'Codex 任务已关闭。') ||
            (error.status === 404 && !expiredFile)) fail(error);
        else setResult({ path, version, error: expiredFile ? t('文件记录已过期，请刷新项目。')
          : error.detail === '敏感文件不提供差异预览。' ? t('这个文件不能在这里显示。') : error.message });
      }
    }
    queueMicrotask(read);
    return () => {
      clearTimeout(retryTimer);
      controller.abort();
    };
  }, [path, version, projectFile]);
  return result?.path === path && result.version === version ? result : null;
}

function Counts({ file }) {
  return <span className="codex-counts numeric">
    {file.added != null && <span>+{file.added}</span>}
    {file.removed != null && <span>−{file.removed}</span>}
  </span>;
}

function Pending({ result }) {
  return result?.error ? <p role="alert">{result.error}</p> : <p role="status">{t('正在读取…')}</p>;
}

function FileDiff({ file, data, result, retry }) {
  const rounds = data && (data.rounds ?? [{ diff: data.diff }]);
  const omitted = data?.truncated && !rounds.some(round => round.diff);
  return <div className="codex-stack codex-file-diff">
    <div className="codex-change-bar"><bdi>{file.path}</bdi><Counts file={file} /></div>
    {data?.has_escapes && <strong className="codex-outside">{t('包含不可见字符，已用 {p1} 标出', { p1: '\\uXXXX' })}</strong>}
    {data?.truncated && !omitted && <strong className="codex-outside">{t('改动过大，只显示开头部分。')}</strong>}
    {file.secret ? <p>{t('只显示文件名和行数，不传送内容。请在电脑上查看。')}</p>
      : file.refused ? <p>{t('这个文件不能在这里显示。')}</p>
      : !data ? <><Pending result={result} />{result?.error && <Button onClick={retry}>{t('重试')}</Button>}</>
      : data.binary ? <p>{t('二进制文件，无法显示文本改动。')}</p>
      : omitted ? <strong className="codex-outside">{t('已达到预览上限，此文件的改动内容已省略。')}</strong>
      : <Diff rounds={rounds} />}
  </div>;
}

function splitPath(path) {
  const split = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'));
  return { name: path.slice(split + 1), folder: split < 0 ? '' : path.slice(0, split || 1) };
}

function FileLabel({ file }) {
  const { name, folder } = splitPath(file.path);
  const old = file.old_path && splitPath(file.old_path);
  const moved = old && old.folder !== folder;
  const labels = [
    kinds[file.change] && t(kinds[file.change]), file.untracked && t('未跟踪'), file.before_task && t('任务前就有'),
    file.outside_project && <span className="codex-outside">{t('在项目文件夹之外')}</span>,
    file.secret && <span className="codex-outside">{t('可能有密钥')}</span>, file.binary && t('二进制文件'),
  ].filter(Boolean);
  return <span title={old ? file.old_path + ' → ' + file.path : file.path}>
    {old && <><bdi>{old.name}</bdi> → </>}<bdi>{name}</bdi>
    {(folder || moved) && <small>
      {moved && <><bdi>{old.folder || '.'}</bdi> → </>}<bdi>{folder || '.'}</bdi>
    </small>}
    {labels.length > 0 && <small>{labels.map((label, index) =>
      <Fragment key={index}>{index > 0 && ' · '}{label}</Fragment>)}</small>}
  </span>;
}

const canPreview = file => !file.secret && !file.binary && !file.refused;

function FileList({ files, phone, projectPath, onFailure }) {
  const [id, setId] = useState(() => {
    if (projectPath) return null;
    const first = files.find(file => canPreview(file) && file.rounds?.some(round => round.diff));
    return (first ?? files[0]).id;
  });
  const [attempt, setAttempt] = useState(0);
  const selected = files.find(file => file.id === id);
  const path = projectPath && selected && canPreview(selected)
    ? projectPath + '/' + encodeURIComponent(id) : null;
  const result = useChanges(path, attempt, onFailure, true);
  const retry = () => setAttempt(n => n + 1);
  const preview = selected && <FileDiff key={id} file={selected} data={path ? result?.data : selected}
    result={result} retry={retry} />;
  return <div className="codex-files">
    <div className="codex-file-list" role="group" aria-label={t('文件')}>
      {files.map(file => {
        const open = file.id === id;
        return <div key={file.id}>
          <button type="button" aria-pressed={phone ? undefined : open} aria-expanded={phone ? open : undefined}
            onClick={() => open && result?.error ? retry() : setId(phone && open ? null : file.id)}>
            <FileLabel file={file} />
            <Counts file={file} />
            {phone && <ChevronRight size={16} aria-hidden="true" />}
          </button>
          {phone && open && preview}
        </div>;
      })}
    </div>
    {!phone && (preview || <p className="muted">{t('选择文件查看改动。')}</p>)}
  </div>;
}

function ProjectInfo({ data }) {
  if (!data) return null;
  if (!data.available) return <span>{t(reasons[data.reason] ?? reasons.failed)}</span>;
  return <span><bdi>{data.detached ? t('分离的 HEAD') : data.branch}</bdi>
    {data.ahead > 0 && ' · ' + t('比上次同步的远端多 {p1} 个提交', { p1: data.ahead })}
    {data.behind > 0 && ' · ' + t('比上次同步的远端少 {p1} 个提交', { p1: data.behind })}
    {' · ' + t(data.truncated ? '至少 {p1} 个文件未提交' : '{p1} 个文件未提交', { p1: data.files.length })}</span>;
}

export default function CodexChanges({ task, active, phone, onFailure }) {
  const { changes } = task;
  const [scope, setScope] = useState('task');
  const [refresh, setRefresh] = useState(0);
  const project = scope === 'project';
  const base = '/api/codex-tasks/' + encodeURIComponent(task.id) + '/changes';
  const taskResult = useChanges(active ? null : base, changes.revision, onFailure);
  const projectPath = base + '/project';
  const projectResult = useChanges(!active && refresh ? projectPath : null, refresh, onFailure);
  const result = project ? projectResult : taskResult;
  const data = result?.data;
  return <section className="codex-stack codex-changes">
    <div className="codex-change-bar">
      <h3>{t('改动')}{!project && <> · {t('{p1} 个文件', { p1: changes.files })} <Counts file={changes} /></>}</h3>
      {!active && <Segmented label={t('改动范围')} value={scope} onChange={value => {
        setScope(value);
        if (value === 'project' && !refresh) setRefresh(1);
      }} options={[{ value: 'task', label: t('这次任务') }, { value: 'project', label: t('整个项目') }]} />}
    </div>
    {!active && <>
      {project && <div className="codex-change-bar">
        <ProjectInfo data={data} />
        <IconButton label={t('刷新')} disabled={!result} onClick={() => setRefresh(n => n + 1)}><RefreshCw size={16} /></IconButton>
      </div>}
      {data?.truncated && <strong className="codex-outside">{t('改动列表过大，部分内容未显示。')}</strong>}
      {!data ? <Pending result={result} /> : data.files.length ?
        <FileList key={scope} files={data.files} projectPath={project ? projectPath : null} phone={phone} onFailure={onFailure} />
        : !project && !data.truncated && <p>{t('这次任务没有直接编辑文件。')}</p>}
      {!project && changes.commands > 0 && <small className="muted">
        {t('这里只列出 Codex 直接编辑的文件。它还运行过 {p1} 条命令，命令造成的改动请在“整个项目”里看。', { p1: changes.commands })}
      </small>}
    </>}
  </section>;
}
