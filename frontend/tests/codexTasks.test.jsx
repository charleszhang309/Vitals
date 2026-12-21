import { useState } from 'react';
import { readFileSync } from 'node:fs';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { Bot } from 'lucide-react';
import AiTasksWidget from '../src/AiTasksWidget.jsx';
import { SettingsSessionContext } from '../src/SettingsForm.jsx';
import TaskSettingsForm from '../src/TaskSettingsForm.jsx';
import { codexSettingsSaved, receiveAiTasks } from '../src/aiTasks.js';
import { setLocale, t } from '../src/i18n/messages.js';
import english from '../src/i18n/en-US.js';

const base = '/api/codex-tasks';
const access = { enabled: true, available: true, allowed: true, projects: [{ id: 'p', name: 'Project' }] };
const row = { id: 'codex:host:abc', managed: true, revision: 1, client: 'vitals', tool: 'codex', title: 'Build',
  device_name: 'PC', device_id: 'host', project: 'Project', state: 'needs_user', detail: 'approval',
  turn_started_at: 1000, last_activity_at: 5000 };
const snapshot = { enabled: false, codex_tasks_enabled: true, devices: [], tasks: [row], retention_hours: 12 };
const command = { id: 'one', kind: 'command', command: '<img src=x> https://example.com', cwd: 'D:\\Repo', reason: 'Reason',
  extra_access: ['example.com'], decisions: ['accept', 'decline'], truncated: false };
const task = { ...row, id: 'abc', prompt: 'Private prompt', started_at: 1000, updated_at: 5000,
  steps: [{ id: 's', text: 'Inspect', status: 'done', at: 2000 }], request: command, pending_count: 2,
  history: [{ at: 3000, label: 'Check', device_name: 'Phone', outcome: 'accepted' }] };
const done = { ...task, state: 'completed', request: null, result: '<script>done</script>', revision: 3 };
const json = (value, status = 200) => Response.json(value, { status });
const button = name => screen.getByRole('button', { name });
const click = name => fireEvent.click(button(name));
const flush = async callback => act(async () => { callback?.(); });
const advance = ms => act(() => vi.advanceTimersByTime(ms));

function Card({ offline }) {
  const [open, setOpen] = useState(false);
  return <AiTasksWidget title="AI Tasks" Icon={Bot} hostName="PC" offline={offline}
    detailOpen={open} onOpen={() => setOpen(true)} onClose={() => setOpen(false)} />;
}

let current, permission, posts, respond;
beforeEach(() => {
  vi.useFakeTimers();
  setLocale('en-US');
  receiveAiTasks(snapshot);
  current = task;
  permission = access;
  posts = [];
  respond = () => json(done);
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    if (url.pathname === base + '/access') return json(permission);
    if (options.method === 'POST') {
      posts.push([url.pathname, JSON.parse(options.body)]);
      return respond();
    }
    if (url.pathname === base + '/abc') return json(current);
    throw new Error(url.pathname);
  }));
});
afterEach(() => vi.useRealTimers());

async function open(request = command) {
  current = { ...task, request };
  const view = render(<Card />);
  await flush();
  await flush(() => click('View'));
  return view;
}

it('keeps the exact wrapper visible below the preview and desktop actions inside the card', async () => {
  const full = '"C:\\PowerShell\\pwsh.exe" -Command \'Get-Content README\'';
  const view = await open({ ...command, command: full, inner_command: 'Get-Content README' });
  expect([...view.container.querySelectorAll('pre')].map(node => node.textContent)).toEqual(['Get-Content README', full]);
  expect(screen.getByText('Full command to run')).toBeTruthy();
  expect(view.container.querySelector('.codex-main .codex-footer')).toBeTruthy();
});

it('warns when additional write access reaches outside the project', async () => {
  await open({ ...command, extra_access: ['写入 D:/other'],
    extra_folders: { 0: { label: '写入', info: { text: 'D:/other', outside: true } } } });
  expect(screen.getByText('D:/other').parentElement.textContent).toContain('Outside the project folder');
});

it('separates phone actions and shows path titles and outside warnings for moves', async () => {
  vi.spyOn(window, 'matchMedia').mockReturnValue({ matches: true });
  const file = { path: 'D:\\Repo\\a', path_info: { text: 'a', full: 'D:\\Repo\\a' }, move_path: 'D:\\b',
    move_info: { text: 'D:\\b', outside: true }, change: 'update', added: 1, removed: 0, diff: '+new' };
  const view = await open({ ...command, kind: 'file', files: [file] });
  expect(view.container.querySelector('.codex-review > .codex-footer')).toBeTruthy();
  expect(screen.getByTitle(file.path).textContent).toBe('a');
  expect(screen.getByText(file.move_path)).toBeTruthy();
  expect(screen.getByText(/Outside the project folder/)).toBeTruthy();
});

it('leaves the disabled card silent across frames and sheet changes', async () => {
  const off = { ...snapshot, enabled: true, codex_tasks_enabled: false, tasks: [] };
  receiveAiTasks(off);
  render(<Card />);
  await flush(() => click(t('查看{p1}详情', { p1: 'AI Tasks' })));
  await flush(() => receiveAiTasks({ ...off }));
  advance(90000);
  expect(fetch).not.toHaveBeenCalled();
  expect(screen.queryByRole('button', { name: 'New Codex task' })).toBeNull();
});

it('never probes older Windows frames and offers New on an empty enabled frame without collection', async () => {
  const frame = { enabled: true, tasks: [], devices: [], retention_hours: 12 };
  receiveAiTasks(frame);
  render(<SettingsSessionContext.Provider value={{ platform: 'windows' }}><Card /></SettingsSessionContext.Provider>);
  await flush();
  expect(fetch).not.toHaveBeenCalled();
  await flush(() => receiveAiTasks({ ...frame }));
  await flush(() => click(t('查看{p1}详情', { p1: 'AI Tasks' })));
  expect(fetch).not.toHaveBeenCalled();
  await flush(() => receiveAiTasks({ ...snapshot, tasks: [] }));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(screen.getAllByRole('button', { name: 'New Codex task', hidden: true }).length).toBeGreaterThan(0);
});

it('keeps local enablement across collection-only snapshots and revokes an open draft on disable', async () => {
  codexSettingsSaved(true, true);
  receiveAiTasks({ enabled: false, tasks: [], devices: [] });
  render(<Card />);
  await flush();
  await flush(() => click('New Codex task'));
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Sensitive' } });
  await flush(() => codexSettingsSaved(false));
  expect(screen.queryByRole('textbox')).toBeNull();
  expect(screen.getByRole('alert').textContent).toContain('turned off');
});

it('only offers View and New with permission, including when collection is off', async () => {
  permission = { ...access, allowed: false, projects: [] };
  render(<Card />);
  await flush();
  expect(screen.getByText('Build')).toBeTruthy();
  expect(screen.queryByText('View')).toBeNull();
  expect(screen.queryByRole('button', { name: 'New Codex task' })).toBeNull();
  permission = access;
  await flush(() => receiveAiTasks({ ...snapshot }));
  expect(button('New Codex task')).toBeTruthy();
  expect(button('View')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull();
  advance(90000);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it('opens managed rows from the list and retains status-only instructions for external tasks', async () => {
  receiveAiTasks({ ...snapshot, enabled: true, tasks: [row, { ...row, managed: false, id: 'b', title: 'External', client: 'desktop' }] });
  render(<Card />);
  await flush();
  expect(screen.getAllByText('View')).toHaveLength(1);
  await flush(() => click(t('查看{p1}详情', { p1: 'AI Tasks' })));
  expect(screen.getByText(t('在 {p1} 上的 {p2} 里批准或回复后，这里会自动更新。', { p1: 'PC', p2: 'Codex' }))).toBeTruthy();
  const opener = button(t('查看{p1}详情', { p1: 'Build' }));
  await flush(() => fireEvent.click(opener));
  expect(screen.getByText(task.prompt)).toBeTruthy();
  fireEvent.keyDown(document, { key: 'Escape' });
  expect(screen.queryByText(task.prompt)).toBeNull();
  expect(document.activeElement).toBe(opener);
});

it('renders plain text, requires a fresh guard for a new id and ignores policy decisions', async () => {
  const view = await open();
  expect(view.container.querySelector('pre').textContent).toBe(command.command);
  expect(view.container.querySelector('pre :is(img, a)')).toBeNull();
  for (const text of ['example.com', command.cwd, /Reason from Codex: Reason/, 'Inspect', /Approved Check/, /More requests pending: 1/]) {
    expect(screen.getByText(text)).toBeTruthy();
  }
  expect(screen.getByText('Phone').closest('p').textContent).toContain('Phone · Approved Check');
  expect(button('Approve once').disabled).toBe(true);
  expect(screen.queryByText('Approve for this task')).toBeNull();
  advance(600);
  expect(button('Approve once').disabled).toBe(false);
  expect(document.activeElement).not.toBe(button('Approve once'));
  fireEvent.keyDown(document, { key: 'Enter' });
  expect(posts).toEqual([]);
  current = { ...task, revision: 2, request: { ...command, id: 'two', decisions: ['acceptForSession', 'acceptWithExecpolicyAmendment'] } };
  await flush(() => receiveAiTasks({ ...snapshot, tasks: [{ ...row, revision: 2 }] }));
  expect(screen.queryByText('Approve once')).toBeNull();
  expect(screen.queryByText('Decline')).toBeNull();
  advance(599);
  click('Approve for this task');
  expect(posts).toEqual([]);
  advance(1);
  await flush(() => click('Approve for this task'));
  expect(posts).toEqual([[base + '/abc/requests/two', { decision: 'acceptForSession' }]]);
  expect(screen.getByText(done.result)).toBeTruthy();
});

it('keeps all file changes as text and opens only the first diff', async () => {
  const files = ['a', 'b'].map(path => ({ path, added: 1, removed: 1, change: 'update', diff: '-before\n+<b>after</b>' }));
  const view = await open({ ...command, kind: 'file', files });
  expect([...view.container.querySelectorAll('details')].map(node => node.open)).toEqual([true, false]);
  expect(view.container.querySelector('pre').textContent).toBe(files[0].diff);
  advance(600);
  await flush(() => click('Approve changes'));
  expect(posts[0][1]).toEqual({ decision: 'accept' });
});

it('refreshes only on a new revision, ignores late older data and stops reading on close', async () => {
  await open();
  const reads = () => fetch.mock.calls.filter(([url, options]) => url.pathname === base + '/abc' && !options.method);
  await flush(() => receiveAiTasks({ ...snapshot }));
  expect(reads()).toHaveLength(1);
  await flush(() => receiveAiTasks({ ...snapshot, tasks: [{ ...row, revision: 2 }] }));
  expect(reads()).toHaveLength(2);
  expect(button('Approve once').disabled).toBe(true);
  fireEvent.keyDown(document, { key: 'Escape' });
  await flush(() => receiveAiTasks({ ...snapshot, tasks: [{ ...row, revision: 3 }] }));
  expect(reads()).toHaveLength(2);
  expect(screen.queryByText(task.prompt)).toBeNull();
});

it('permits only decline on truncated requests', async () => {
  await open({ ...command, truncated: true, decisions: ['accept', 'acceptForSession', 'decline'] });
  expect(screen.getByRole('alert').textContent).toContain('too long');
  expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull();
  advance(600);
  await flush(() => click('Decline'));
  expect(posts[0][1]).toEqual({ decision: 'decline' });
});

it('sends ordered answers using options and own text', async () => {
  await open({ ...command, kind: 'question', decisions: [], questions: [
    { title: 'Choose', options: [{ id: 'opaque', label: 'Fix', description: 'All' }], allow_text: false },
    { title: 'Why?', options: [], allow_text: true },
  ] });
  advance(600);
  fireEvent.click(screen.getByRole('radio'));
  expect(button('Send answer').disabled).toBe(true);
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Because' } });
  await flush(() => click('Send answer'));
  expect(posts[0][1]).toEqual({ answers: ['opaque', 'Because'] });
});

it('waits for the server, freezes decisions during submission, and adopts a 409 replacement', async () => {
  let finish;
  respond = () => new Promise(resolve => { finish = resolve; });
  await open();
  advance(600);
  click('Approve once');
  expect(screen.getByText(command.command)).toBeTruthy();
  expect(button('Decline').disabled).toBe(true);
  expect(button('Interrupt').disabled).toBe(true);
  expect(screen.getByRole('dialog').querySelector('.modal-close').disabled).toBe(true);
  await flush(() => finish(json({ detail: 'changed', task: { ...task, revision: 2, request: { ...command, id: 'two', command: 'new' } } }, 409)));
  expect(screen.getByText('Handled on another device')).toBeTruthy();
  expect(screen.getByText('new')).toBeTruthy();
  expect(button('Approve once').disabled).toBe(true);
});

it('drops a managed task when a restart leaves only a collector row', async () => {
  await open();
  await flush(() => receiveAiTasks({ ...snapshot, enabled: true, tasks: [{ ...row, managed: false }] }));
  expect(screen.queryByText(task.prompt)).toBeNull();
  expect(screen.getByRole('alert').textContent).toContain('restarted');
});

it('requires explicit confirmation to interrupt', async () => {
  await open();
  click('Interrupt');
  click('Cancel');
  expect(posts).toEqual([]);
  click('Interrupt');
  respond = () => json({ ...done, state: 'interrupted', result: null });
  await flush(() => click('Confirm interrupt'));
  expect(posts).toEqual([[base + '/abc/interrupt', {}]]);
  expect(screen.getByText(t('已中断'))).toBeTruthy();
});

it('retains the failed draft and UUID, starts in write mode and opens the created task', async () => {
  receiveAiTasks({ ...snapshot, tasks: [] });
  render(<Card />);
  await flush();
  await flush(() => click('New Codex task'));
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Do this' } });
  respond = () => json({ detail: '无法安全启动 Codex 任务。' }, 409);
  await flush(() => click('Start task'));
  expect(screen.getByRole('alert').textContent).toContain('safely');
  expect(screen.getByRole('textbox').value).toBe('Do this');
  respond = () => json(task, 201);
  await flush(() => click('Start task'));
  expect(posts[0]).toEqual([base, { client_request_id: expect.stringMatching(/^[a-f0-9-]{36}$/), prompt: 'Do this', project_id: 'p', access: 'write' }]);
  expect(posts[1]).toEqual(posts[0]);
  expect(screen.getByText(task.prompt)).toBeTruthy();
});

it.each(['403', 'off', 'offline', 'revoked'])('clears sensitive data on %s', async reason => {
  const view = await open();
  advance(600);
  if (reason === '403') {
    respond = () => json({}, 403);
    await flush(() => click('Decline'));
  } else if (reason === 'offline') view.rerender(<Card offline />);
  else {
    permission = { allowed: false, reason: 'device_not_allowed' };
    await flush(() => receiveAiTasks({ ...snapshot, codex_tasks_enabled: reason !== 'off' }));
  }
  expect(screen.getByRole('alert')).toBeTruthy();
  expect(screen.queryByText(command.command)).toBeNull();
  expect(screen.queryByText(task.prompt)).toBeNull();
});

it('confirms enable, verifies paths and saves only explicitly selected devices through the settings draft', async () => {
  const config = { revision: 'r', ai_tasks: { enabled: false, codex: true, claude_code: true,
    retention_hours: 12, claude_hooks: {} }, codex_tasks: { enabled: false, devices: [], projects: [] } };
  const save = vi.fn(async patch => patch);
  vi.stubGlobal('fetch', vi.fn(async (url, options) => url.pathname.endsWith('/devices')
    ? json({ devices: [{ node_id: 'i', name: 'Phone', os: 'iOS', online: true }] })
    : json({ name: 'Repo', path: JSON.parse(options.body).path.toUpperCase() })));
  render(<TaskSettingsForm devices={[]} platform="windows" hostName="PC" config={config} saveConfig={save} />);
  const form = within(screen.getByRole('form'));
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(form.getByRole('switch', { name: t('允许启动和处理 Codex 任务') }));
  expect(screen.getByText(/run commands on this computer/)).toBeTruthy();
  expect(fetch).not.toHaveBeenCalled();
  await flush(() => click('Confirm and enable'));
  const phone = form.getByRole('switch', { name: 'Phone' });
  expect(phone.checked).toBe(false);
  fireEvent.click(phone);
  fireEvent.change(form.getByRole('textbox'), { target: { value: 'd:\\repo' } });
  await flush(() => click('Add folder'));
  await flush(() => click('Save'));
  expect(fetch.mock.calls.map(([url]) => url.pathname)).toEqual(['/api/setup/codex-tasks/devices', '/api/setup/codex-tasks/check-project']);
  expect(save).toHaveBeenCalledWith({ revision: 'r', codex_tasks: { enabled: true, devices: [{ node_id: 'i', name: 'Phone' }],
    projects: [{ name: 'Repo', path: 'D:\\REPO', id: expect.any(String) }] } });
});

it('pins the first list revision, routes field errors and preserves scalar edits across a shared conflict', async () => {
  const config = { revision: 'r1', ai_tasks: { enabled: false, codex: true, claude_code: true,
    retention_hours: 12, claude_hooks: {} }, codex_tasks: { enabled: true, devices: [], projects: [] } };
  const fresh = { ...config, revision: 'r2' };
  const reload = vi.fn(async () => fresh);
  const save = vi.fn().mockRejectedValueOnce({ status: 422, detail: [
    { loc: ['body', 'codex_tasks', 'devices', 0], type: 'value_error', msg: 'Bad device' },
    { loc: ['body', 'ai_tasks', 'retention_hours'], type: 'value_error', msg: 'Bad retention' },
  ] }).mockRejectedValueOnce({ status: 409, code: 'config_changed' }).mockResolvedValue(fresh);
  vi.stubGlobal('fetch', vi.fn(async () => json({ devices: [{ node_id: 'a', name: 'Phone' }] })));
  const page = data => <TaskSettingsForm config={data} saveConfig={save} reload={reload} platform="windows" devices={[]} />;
  const view = render(page(config));
  await flush();
  fireEvent.click(screen.getByRole('switch', { name: 'Phone' }));
  click(t('{p1} 小时', { p1: 24 }));
  view.rerender(page(fresh));
  await flush(() => click('Save'));
  expect(save).toHaveBeenCalledWith({ revision: 'r1', ai_tasks: { retention_hours: 24 },
    codex_tasks: { devices: [{ node_id: 'a', name: 'Phone' }] } });
  expect(screen.getByText('Bad device').closest('.codex-settings')).toBeTruthy();
  expect(screen.getByText('Bad retention').closest('.settings-switches')).toBeTruthy();
  await flush(() => click('Save'));
  expect(reload).toHaveBeenCalledOnce();
  expect(screen.getByRole('switch', { name: 'Phone' }).checked).toBe(false);
  await flush(() => click('Save'));
  expect(save.mock.calls[2][0]).toEqual({ revision: 'r2', ai_tasks: { retention_hours: 24 } });
});

it('translates all Chinese task UI literals, including dynamic labels', () => {
  for (const file of ['TaskSettingsForm', 'CodexSettings', 'CodexTask', 'CodexSheet', 'AiTasksWidget', 'AiTasksDetail']) {
    const source = readFileSync('src/' + file + '.jsx', 'utf8');
    for (const [, key] of source.matchAll(/'([^'\n]*[\u4e00-\u9fff][^'\n]*)'/g)) expect(english[key], key).toBeTruthy();
  }
});


it('renders the normalized command and escape warning with line breaks and tabs intact', async () => {
  const text = 'echo\n\tline\nend\\u000d\\u202e\\u200b';
  const view = await open({ ...command, command: text, has_escapes: true, decisions: ['decline'] });
  expect(view.container.querySelector('pre').textContent).toBe(text);
  expect(screen.getByRole('alert').textContent).toContain('\\uXXXX');
  expect(screen.queryByRole('button', { name: /Approve/ })).toBeNull();
});

it('groups large diffs, bounds alternating highlights and mounts on expand', async () => {
  const files = ['\n'.repeat(90000) + '+\ta\n+b\n-c\n', '+\n-\n'.repeat(10000)]
    .map((diff, i) => ({ diff, path: String(i), change: 'update', added: 1, removed: 1 }));
  const view = await open({ ...command, kind: 'file', files });
  const [first, second] = view.container.querySelectorAll('details');
  expect(first.querySelector('pre').textContent).toBe(files[0].diff);
  expect(first.querySelectorAll('[data-sign]')).toHaveLength(3);
  expect(second.querySelector('pre')).toBeNull();
  await flush(() => {
    second.open = true;
    fireEvent(second, new Event('toggle'));
  });
  expect(second.querySelector('pre').textContent).toBe(files[1].diff);
  expect(second.querySelectorAll('span').length).toBeLessThan(10);
});

it('finishes slow detail reads under fast revisions and fetches just the newest remaining revision', async () => {
  const frame = revision => ({ ...snapshot, codex_tasks_revision: 'auth', tasks: [{ ...row, revision }] });
  receiveAiTasks(frame(1));
  await open();
  const reads = [];
  fetch.mockImplementation((url, { signal }) => new Promise(resolve => reads.push({ url, signal, resolve })));
  for (const revision of [2, 3, 4, 5]) await flush(() => receiveAiTasks(frame(revision)));
  expect(reads).toHaveLength(1);
  expect(reads[0].signal.aborted).toBe(false);
  await flush(() => reads[0].resolve(json({ ...task, revision: 2, prompt: 'Intermediate' })));
  expect(screen.getByText('Intermediate')).toBeTruthy();
  expect(reads).toHaveLength(2);
  await flush(() => reads[1].resolve(json({ ...done, revision: 5 })));
  expect(screen.getByText(done.result)).toBeTruthy();
});

it('drops private content immediately on an access revision without task activity', async () => {
  receiveAiTasks({ ...snapshot, codex_tasks_revision: 'a' });
  await open();
  let finish;
  fetch.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  await flush(() => receiveAiTasks({ ...snapshot, codex_tasks_revision: 'b' }));
  expect(screen.queryByText(task.prompt)).toBeNull();
  await flush(() => finish(json({ allowed: false, reason: 'device_not_allowed' })));
  expect(screen.queryByText(task.prompt)).toBeNull();
});

it('can interrupt from both buttons while decisions wait for a fresh revision', async () => {
  receiveAiTasks({ ...snapshot, codex_tasks_revision: 'a' });
  await open();
  advance(600);
  fetch.mockImplementationOnce(() => new Promise(() => {}));
  for (const revision of [2, 3]) {
    await flush(() => receiveAiTasks({ ...snapshot, codex_tasks_revision: 'a', tasks: [{ ...row, revision }] }));
  }
  expect(button('Decline').disabled).toBe(true);
  click('Interrupt task');
  click('Cancel');
  click('Interrupt');
  await flush(() => click('Confirm interrupt'));
  expect(posts).toEqual([[base + '/abc/interrupt', {}]]);
});

it.each([true, false])('hides an in-flight draft while rechecking and restores it only if allowed (%s)', async allowed => {
  const frame = revision => ({ ...snapshot, tasks: [], codex_tasks_revision: revision });
  receiveAiTasks(frame('a'));
  render(<Card />);
  await flush();
  await flush(() => click('New Codex task'));
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Private draft' } });
  let finishPost, finishCheck;
  respond = () => new Promise(resolve => { finishPost = resolve; });
  await flush(() => click('Start task'));
  const signal = fetch.mock.calls.at(-1)[1].signal;
  fetch.mockImplementationOnce(() => new Promise(resolve => { finishCheck = resolve; }));
  await flush(() => receiveAiTasks(frame('b')));
  expect(screen.queryByDisplayValue('Private draft')).toBeNull();
  expect(signal.aborted).toBe(false);
  await flush(() => finishPost(json({ detail: '任务记录已满，请稍后重试。' }, 429)));
  await flush(() => finishCheck(json({ ...access, allowed })));
  if (!allowed) {
    await flush(() => receiveAiTasks(frame('c')));
    expect(screen.getByRole('textbox').value).toBe('');
    return;
  }
  expect(screen.getByRole('textbox').value).toBe('Private draft');
  expect(screen.getByRole('alert').textContent).toContain('history is full');
  respond = () => json(task, 201);
  await flush(() => click('Start task'));
  expect(posts[1]).toEqual(posts[0]);
});
