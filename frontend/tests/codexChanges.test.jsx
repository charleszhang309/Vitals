import { StrictMode } from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import CodexSheet from '../src/CodexSheet.jsx';
import CodexTask from '../src/CodexTask.jsx';
import { request } from '../src/api.js';
import { setLocale } from '../src/i18n/messages.js';

const task = { id: 'abc', state: 'completed', revision: 2, title: 'Build', steps: [], history: [], started_at: 0,
  ended_at: 2000, changes: { files: 1, commands: 2, added: 2, removed: 1, revision: 1 } };
const file = { id: 'a', path: 'src/app.js', old_path: 'src/old.js', change: 'rename', added: 2, removed: 1,
  has_escapes: true, truncated: true, outside_project: true, rounds: [
    { round: 1, diff: '@@ -8,2 +12,2 @@\n same\n-old\n+<script>hello</script>\n\\ No newline at end of file\n@@ -20 +40 @@\n context\n' },
    { round: 3, diff: '@@ -0,0 +1 @@\n+new\n' }] };
const project = { available: true, branch: 'main', ahead: 2, behind: 1, files: [
  { path: 'notes.md', id: 'doc', change: 'update', before_task: true },
  { path: '.env', id: 'secret', secret: true }, { path: 'bin.dat', id: 'bin', binary: true }] };
const base = '/api/codex-tasks/abc';
const changes = base + '/changes';
const paths = () => fetch.mock.calls.map(([url]) => url.pathname);
const click = name => fireEvent.click(screen.getByRole('button', { name }));
const show = data => <StrictMode><CodexTask task={data} /></StrictMode>;
function setPhone(phone) {
  const matchMedia = window.matchMedia.bind(window);
  vi.spyOn(window, 'matchMedia').mockImplementation(query =>
    query === '(max-width: 620px)' ? { ...matchMedia(query), matches: phone } : matchMedia(query));
}
let taskData, projectData;
beforeEach(() => {
  setLocale('en-US');
  taskData = { files: [file], revision: 1, commands: 2, truncated: true };
  projectData = project;
  vi.stubGlobal('fetch', vi.fn(async url => {
    if (url.pathname === changes) return Response.json(taskData);
    if (url.pathname === changes + '/project') return Response.json(projectData);
    if (url.pathname === changes + '/project/doc') return Response.json({ diff: '@@ -1 +1 @@\n+project text' });
    if (url.pathname === base) return Response.json(task);
    throw Error(url.pathname);
  }));
});

const steps = ['Read', 'Edit'].map((text, id) => ({ text, id, status: 'done', at: 1000 }));

it.each([false, true])('puts finished changes directly below the result and folds only the steps (phone: %s)', async phone => {
  setPhone(phone);
  setLocale('zh-CN');
  const view = render(show({ ...task, prompt: 'Fix it', result: 'Fixed', steps }));
  await screen.findByText('第 3 轮');
  const review = view.container.querySelector('.codex-review[data-finished]');
  const scroll = review.querySelector('.codex-scroll');
  expect(scroll.querySelector('.codex-main + .codex-changes + .codex-progress')).toBeTruthy();
  expect(scroll.firstElementChild.textContent).toContain('Fixed');
  expect([...scroll.lastElementChild.children].map(node => node.firstElementChild.textContent))
    .toEqual(['你的要求', '进度（2 步）', '处理记录']);
  const summary = screen.getByText('进度（2 步）');
  expect(summary.parentElement.open).toBe(false);
  fireEvent.click(summary);
  expect(summary.parentElement.open).toBe(true);
  expect(summary.parentElement.querySelectorAll('.codex-step')).toHaveLength(2);
});

it('keeps progress open without file edits and the original columns for running and pending tasks', async () => {
  const view = render(show({ ...task, steps, changes: undefined }));
  expect(screen.getByText('Progress (2 steps)').parentElement.open).toBe(true);
  const running = { ...task, steps, state: 'running' };
  for (const current of [running, { ...running, state: 'needs_user', request: { id: 'q', kind: 'command' } }]) {
    view.rerender(show(current));
    const review = view.container.querySelector('.codex-review');
    expect(review.hasAttribute('data-finished')).toBe(false);
    expect(review.querySelector('.codex-scroll > .codex-progress + .codex-main')).toBeTruthy();
    expect(screen.getByText('Progress').closest('details')).toBeNull();
  }
  taskData = { files: [], commands: 2, revision: 1 };
  view.rerender(show({ ...task, steps, changes: { ...task.changes, files: 0 } }));
  await screen.findByText(/no direct file edits/);
  expect(screen.getByText('Progress (2 steps)').parentElement.open).toBe(true);
});

it('keeps the folder on its own line and groups labels with inline warnings', async () => {
  projectData = { ...project, files: [
    { ...project.files[1], path: 'private\\.env', change: 'add', untracked: true, before_task: true },
    { ...project.files[0], change: 'delete' },
  ] };
  await openProject();
  const button = screen.getByRole('button', { name: /\.env/ });
  expect([...button.querySelectorAll('small')].map(node => node.textContent))
    .toEqual(['private', 'Added · Untracked · Changed before the task · May contain secrets']);
  expect(button.querySelector('.codex-outside').textContent).toBe('May contain secrets');
  expect(screen.getByRole('button', { name: /notes.md/ }).textContent).toContain('Deleted · Changed before the task');
});

const blocked = [
  { id: 's', path: '.env', secret: true },
  { id: 'b', path: 'asset.bin', binary: true },
  { id: 'r', path: 'refused', refused: true, rounds: file.rounds },
  { id: 'o', path: 'omitted', truncated: true, rounds: [] },
];

it.each([false, true])('preselects the first readable diff without reordering files (phone: %s)', async phone => {
  setPhone(phone);
  taskData.files = [...blocked, file, { ...file, id: 'later', path: 'later.js' }];
  const view = render(show(task));
  await screen.findByText('Round 3');
  const buttons = view.container.querySelectorAll('.codex-file-list button');
  expect(buttons[0].textContent).toContain('.env');
  expect(buttons[4].getAttribute(phone ? 'aria-expanded' : 'aria-pressed')).toBe('true');
  expect(buttons[4].textContent).toContain('Renamed · Outside the project folder');
  click(/refused/);
  expect(screen.getByText('This file cannot be shown here.')).toBeTruthy();
  expect(paths()).toEqual([changes]);
});

it('falls back to the first file when no preview can be shown', async () => {
  taskData.files = blocked;
  render(show(task));
  await screen.findByText(/Contents stay/);
  expect(screen.getByRole('button', { name: /\.env/ }).getAttribute('aria-pressed')).toBe('true');
});

it('shows counts only while running and reads once per finished changes revision under StrictMode', async () => {
  const view = render(show({ ...task, changes: undefined }));
  expect(screen.queryByText(/Changes/)).toBeNull();
  view.rerender(show({ ...task, state: 'running' }));
  expect(screen.getByText(/Files \(1\)/)).toBeTruthy();
  expect(screen.queryByText('Entire project')).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
  view.rerender(show(task));
  await screen.findByText('Round 3');
  const lines = [...view.container.querySelectorAll('pre [data-sign]')];
  expect(lines.map(row => [...row.children].slice(0, 2).map(node => node.textContent))).toEqual([
    ['8', '12'], ['9', ''], ['', '13'], ['', ''], ['20', '40'], ['', '1']]);
  expect(lines[1].textContent).toContain('Removed line');
  expect(lines[2].textContent).toContain('Added line +<script>');
  expect(view.container.querySelector('script')).toBeNull();
  expect(screen.getByTitle('src/old.js → src/app.js').textContent).toContain('old.js → app.js');
  expect(view.container.textContent).toMatch(/Outside the project folder/);
  expect(view.container.textContent).toMatch(/invisible characters/i);
  expect(view.container.textContent).toContain('Only the beginning');
  expect(view.container.textContent).toContain('Some content was omitted');
  expect(view.container.textContent).toContain('Commands run (2)');
  view.rerender(show({ ...task, revision: 3 }));
  await act(async () => {});
  expect(paths()).toEqual([changes]);
  taskData = { files: [], commands: 2, revision: 2 };
  view.rerender(show({ ...task, changes: { ...task.changes, files: 0, revision: 2 } }));
  await screen.findByText(/no direct file edits/);
  expect(paths()).toEqual([changes, changes]);
});

it('distinguishes a dropped list, an omitted diff and an empty rename', async () => {
  taskData.files = [];
  const view = render(show(task));
  await screen.findByText(/Some content was omitted/);
  expect(screen.queryByText(/no direct file edits/)).toBeNull();
  taskData = { ...taskData, files: [{ ...file, rounds: [{ round: 1, diff: '' }] },
    { ...file, id: 'pure', old_path: 'before', path: 'after', added: 0, removed: 0,
      truncated: false, rounds: [{ round: 1, diff: '' }] }] };
  view.rerender(show({ ...task, changes: { ...task.changes, revision: 2 } }));
  await screen.findByText(/Changes to this file were omitted/);
  expect(screen.queryByText('No text changes.')).toBeNull();
  click(/before.*after/);
  expect(screen.getByText('No text changes.')).toBeTruthy();
});

async function openProject() {
  const view = render(show(task));
  click('Entire project');
  await screen.findByText('notes.md');
  return view;
}

it.each([false, true])('shows only project totals, qualifying truncated lists (%s)', async truncated => {
  projectData = { ...project, truncated };
  await openProject();
  expect(screen.getByRole('heading', { name: 'Changes' })).toBeTruthy();
  expect(screen.getByText(truncated ? /At least 3 uncommitted files/ : /Uncommitted files \(3\)/)).toBeTruthy();
  click('This task');
  expect(screen.getByText(/Files \(1\)/)).toBeTruthy();
});

const busy = '正在读取项目变更，请稍后重试。';
const reject = (status, detail) => fetch.mockImplementationOnce(async () => Response.json({ detail }, { status }));
it.each([
  [403, '此设备没有访问权限。', 'This device does not have access.'],
  [409, '仅支持 Windows 主机。', 'Only Windows hosts are supported.'],
  [409, 'Codex 任务已关闭。', 'Codex tasks are turned off.'],
  [404, '找不到这项任务。', 'Task not found.'],
  [429, busy, 'Project changes are being read. Try again shortly.'],
  [409, '敏感文件不提供差异预览。', 'Diff previews are unavailable for sensitive files.'],
  [409, '这个文件不能在这里显示。', 'This file cannot be shown here.'],
  [404, '找不到这项变更。', 'Change not found.'],
  [409, '无法读取项目变更。', 'Cannot read project changes.'],
])('translates %s %s through request while preserving the raw detail', async (status, detail, message) => {
  reject(status, detail);
  await expect(request(changes + '/project/doc')).rejects.toMatchObject({ status, detail, message });
});

it.each(['找不到这项任务。', '找不到这项变更。'])('handles project-file 404 for %s', async detail => {
  render(<CodexSheet taskId="abc" access={{ allowed: true }} tasks={[]} revoke={vi.fn()} />);
  await screen.findByText('Round 1');
  click('Entire project');
  await screen.findByText('notes.md');
  reject(404, detail);
  click(/notes.md/);
  const expired = detail === '找不到这项任务。';
  await screen.findByText(expired ? /Task not found/ : /File record expired/);
  expect(!!screen.queryByRole('button', { name: /notes.md/ })).toBe(!expired);
});

it.each(['en-US', 'zh-CN'])('uses neutral file refusal text in %s and reloads the selected file', async locale => {
  await openProject();
  setLocale(locale);
  reject(409, '敏感文件不提供差异预览。');
  click(/notes.md/);
  await screen.findByText(locale === 'zh-CN' ? '这个文件不能在这里显示。' : 'This file cannot be shown here.');
  click(/notes.md/);
  await screen.findByText(/project text/);
});

it('retries a failed phone accordion in place and distinguishes an omitted project diff', async () => {
  setPhone(true);
  await openProject();
  reject(409, '这个文件不能在这里显示。');
  click(/notes.md/);
  await screen.findByText('This file cannot be shown here.');
  fetch.mockResolvedValueOnce(Response.json({ diff: '', truncated: true }));
  click(/notes.md/);
  await screen.findByText(/Changes to this file were omitted/);
  expect(screen.queryByText('No text changes.')).toBeNull();
  expect(screen.getByRole('button', { name: /notes.md/ }).getAttribute('aria-expanded')).toBe('true');
});

it('keeps one busy retry across callback changes and sends failures to the latest handler', async () => {
  const old = vi.fn(), latest = vi.fn();
  const sheet = handler => <StrictMode><CodexTask task={task} onChangesFailure={handler} /></StrictMode>;
  const view = render(sheet(old));
  click('Entire project');
  await screen.findByText('notes.md');
  vi.useFakeTimers();
  try {
    reject(429, busy);
    reject(403, '此设备没有访问权限。');
    await act(async () => click(/notes.md/));
    await act(async () => view.rerender(sheet(latest)));
    expect(paths()).toEqual([changes, changes + '/project', changes + '/project/doc']);
    await act(async () => vi.advanceTimersByTimeAsync(150));
    expect(latest).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ status: 403 }));
    expect(old).not.toHaveBeenCalled();
    expect(paths().filter(path => path.endsWith('/doc'))).toHaveLength(2);
  } finally {
    vi.useRealTimers();
  }
});

it.each(['recover', 'exhaust', 'switch', 'close'])('bounds busy retries and cancels on selection change or close (%s)', async mode => {
  const view = await openProject();
  vi.useFakeTimers();
  try {
    for (let i = 0; i < (mode === 'exhaust' ? 4 : 1); i++) reject(429, busy);
    const count = () => paths().filter(path => path.endsWith('/doc')).length;
    await act(async () => click(/notes.md/));
    expect(count()).toBe(1);
    if (mode === 'close') {
      view.unmount();
      expect(vi.getTimerCount()).toBe(0);
      await act(async () => vi.advanceTimersByTimeAsync(3000));
      expect(count()).toBe(1);
      return;
    }
    if (mode === 'switch') click(/bin.dat/);
    await act(async () => vi.advanceTimersByTimeAsync(3000));
    if (mode === 'switch') {
      expect(count()).toBe(1);
      expect(screen.getByText(/No text preview/)).toBeTruthy();
      return;
    }
    if (mode === 'exhaust') {
      expect(count()).toBe(4);
      expect(screen.getByRole('alert').textContent).toMatch(/Project changes are being read/);
      await act(async () => click('Retry'));
    }
    expect(count()).toBe(mode === 'exhaust' ? 5 : 2);
    expect(screen.getByText(/project text/)).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it('opens project files on demand only, with last-sync wording, protected files and explicit refresh', async () => {
  render(show(task));
  await screen.findByText('Round 1');
  click('Entire project');
  await screen.findByText('Changed before the task');
  expect(screen.getByText(/Ahead of the last synced upstream by 2.*Behind the last synced upstream by 1/)).toBeTruthy();
  click(/\.env/);
  expect(screen.getByText(/Contents stay/)).toBeTruthy();
  click(/bin.dat/);
  expect(screen.getByText(/No text preview/)).toBeTruthy();
  expect(paths()).toEqual([changes, changes + '/project']);
  click(/notes.md/);
  await screen.findByText(/project text/);
  click('Refresh');
  await screen.findByText('notes.md');
  expect(screen.queryByText(/project text/)).toBeNull();
  click('This task');
  await screen.findByText('Round 1');
  expect(paths()).toEqual([changes, changes + '/project', changes + '/project/doc', changes + '/project']);
  expect(fetch.mock.calls.every(([, options]) => options.cache === 'no-store' && !options.method)).toBe(true);
});

it.each([['not_a_repo', /not a Git repository/], ['git_missing', /Git was not found/],
  ['unsafe_repo', /untrusted repository/], ['timeout', /Git timed out/], ['failed', /Cannot read project/]])
('explains project failure %s', async (reason, message) => {
  projectData = { available: false, files: [], reason };
  render(show(task));
  click('Entire project');
  await screen.findByText(message);
  if (reason === 'unsafe_repo') expect(document.body.textContent).not.toMatch(/worktree|工作树/i);
});

it('limits mounted rows and keeps only the open phone accordion in the DOM', async () => {
  setPhone(true);
  taskData.files.push({ id: 'b', path: 'big', rounds: [{ round: 1, diff: '+\n-\n'.repeat(5000) + '+end' }] });
  const view = render(show(task));
  await screen.findByText('Round 1');
  const big = screen.getByRole('button', { name: 'big' });
  fireEvent.click(big);
  expect(big.getAttribute('aria-expanded')).toBe('true');
  expect(view.container.querySelectorAll('[data-sign]').length).toBeLessThanOrEqual(180);
  expect(screen.queryByText('Round 1')).toBeNull();
  click('Next page');
  expect(document.activeElement.tagName).toBe('PRE');
  fireEvent.click(big);
  expect(view.container.querySelector('pre')).toBeNull();
});

it.each(['close', 'revocation', 'switch'])('aborts and drops text on %s and never reuses it', async action => {
  const sheet = (id, allowed = true) => <CodexSheet taskId={id} access={{ allowed }} tasks={[]} revoke={vi.fn()} />;
  const view = render(sheet('abc'));
  await screen.findByText('Round 1');
  let finish;
  fetch.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
  click('Entire project');
  await act(async () => {});
  const signal = fetch.mock.calls.at(-1)[1].signal;
  view.rerender(action === 'close' ? null : action === 'switch' ? sheet('other') : sheet('abc', false));
  expect(signal.aborted).toBe(true);
  await act(async () => finish(Response.json(project)));
  expect(screen.queryByText('notes.md')).toBeNull();
  taskData = { ...taskData, files: [], truncated: false };
  view.rerender(sheet('abc'));
  await screen.findByText(/no direct file edits/);
  expect(screen.queryByText('Round 1')).toBeNull();
  expect(paths().filter(p => p === changes)).toHaveLength(2);
});
