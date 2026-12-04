import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { DeckConfigSettings, HealthImportSettings, PeripheralSettings } from '../src/HostDeviceSettings.jsx';
import { TasksDetails, TasksPreview } from '../src/LifeWidgets.jsx';
import { FocusDetails } from '../src/FocusControls.jsx';
import { setLocale } from '../src/i18n/messages.js';

beforeEach(() => setLocale('en-US'));

it('displays a generated health token once and lists import outcomes', async () => {
  const imports = { last_success_at: null, items: [{ file: 'export.json', at: '2026-11-25T10:00:00Z',
    status: 'skipped', reason: 'too_large' }] };
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(imports)));
  const save = vi.fn(async () => ({ ingest_token: 'fixture-token' }));
  function Harness() {
    const [configured, setConfigured] = useState(false);
    return <HealthImportSettings config={{ revision: 'r1', health: { has_ingest_token: configured, export_dir: null } }}
      saveConfig={async (patch) => { setConfigured(true); return save(patch); }} />;
  }
  render(<Harness />);
  expect((await screen.findByText('export.json')).textContent).toBe('export.json');
  expect(screen.getByText(/Skipped · File is too large/)).toBeTruthy();
  const button = screen.getByRole('button', { name: 'Save', exact: true });
  expect(button.disabled).toBe(true);
  fireEvent.click(screen.getByRole('button', { name: 'Generate new token' }));
  fireEvent.click(button);
  expect((await screen.findByDisplayValue('fixture-token')).readOnly).toBe(true);
  expect(save).toHaveBeenCalledWith({ revision: 'r1', health: { ingest_token_action: 'generate' } });
  fireEvent.click(screen.getByRole('button', { name: 'Close token dialog', exact: true }));
  expect(screen.queryByDisplayValue('fixture-token')).toBeNull();
  expect(screen.getByText('Configured', { exact: true })).toBeTruthy();
});

it('keeps Deck IDs and omits saved URLs until a clear or replacement', async () => {
  const save = vi.fn(async () => ({}));
  render(<DeckConfigSettings config={{ revision: 'r1', deck: {
    folders: [{ id: 'projects', name: 'Projects', path: '/Volumes/Projects' }],
    webhooks: [{ id: 'build', name: 'Build', method: 'POST', url_configured: true }],
  } }} saveConfig={save} />);
  expect(screen.queryByLabelText('Webhook URL')).toBeNull();
  expect(screen.getByText('Folder ID: projects')).toBeTruthy();
  fireEvent.click(screen.getByText('GET', { exact: true }));
  fireEvent.click(screen.getByRole('button', { name: 'Save', exact: true }));
  await waitFor(() => expect(save).toHaveBeenCalledWith({ revision: 'r1', deck: { webhooks: [{ id: 'build', name: 'Build', method: 'GET' }] } }));
  await waitFor(() => expect(screen.getByRole('button', { name: 'Save', exact: true }).disabled).toBe(true));
  fireEvent.click(screen.getByRole('button', { name: 'Clear', exact: true }));
  fireEvent.click(screen.getByRole('button', { name: 'Save', exact: true }));
  await waitFor(() => expect(save).toHaveBeenLastCalledWith({ revision: 'r1', deck: {
    webhooks: [{ id: 'build', name: 'Build', method: 'POST', url: null }],
  } }));
});

it('saves a Windows peripheral option independently', async () => {
  const save = vi.fn(async () => ({}));
  render(<PeripheralSettings config={{ revision: 'r2', peripherals_vendor_hid: true, peripherals_include_phones: false }} saveConfig={save} />);
  const saveButton = screen.getByRole('button', { name: 'Save', exact: true });
  expect(saveButton.disabled).toBe(true);
  fireEvent.click(screen.getByRole('switch', { name: 'Show phones' }));
  fireEvent.click(saveButton);
  await waitFor(() => expect(save).toHaveBeenCalledWith({ revision: 'r2', peripherals_include_phones: true }));
});

it('shows the Mac reminder status even when a list has no tasks', () => {
  const status = { list_name: null, last_success_at: null, last_error: 'apple', item_count: null };
  const { rerender } = render(<TasksPreview todos={{ data: { items: [], reminders: status } }} habits={{ data: { items: [] } }} />);
  expect(screen.getByText('Apple Reminders · System default list · Could not read Apple Reminders · Check on your Mac')).toBeTruthy();
  rerender(<TasksPreview todos={{ data: { items: [] } }} habits={{ data: { items: [] } }} />);
  expect(screen.queryByText(/Apple Reminders/)).toBeNull();
});

it('renames tasks and habits inline, and cancels with Escape', async () => {
  const fetch = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal('fetch', fetch);
  const resource = (id, title) => ({ data: { items: [{ id, title, done: false }] }, retry: vi.fn() });
  const todos = resource(1, 'Write');
  const habits = resource(2, 'Walk');
  render(<TasksDetails todos={todos} habits={habits} />);
  fireEvent.doubleClick(screen.getByText('Write'));
  const input = screen.getByRole('textbox', { name: 'Rename', exact: true });
  fireEvent.change(input, { target: { value: 'Write draft' } });
  fireEvent.submit(input.form);
  await waitFor(() => expect(todos.retry).toHaveBeenCalledOnce());
  expect(fetch.mock.calls[0][0].pathname).toBe('/api/todos/1');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ title: 'Write draft' });
  fireEvent.click(screen.getByRole('button', { name: 'Rename Walk' }));
  const habit = screen.getByRole('textbox', { name: 'Rename', exact: true });
  fireEvent.keyDown(habit, { key: 'Escape' });
  expect(screen.queryByRole('textbox', { name: 'Rename', exact: true })).toBeNull();
  expect(fetch).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'Rename Walk' }));
  const edited = screen.getByRole('textbox', { name: 'Rename', exact: true });
  fireEvent.change(edited, { target: { value: 'Walk outside' } });
  fireEvent.submit(edited.form);
  await waitFor(() => expect(habits.retry).toHaveBeenCalledOnce());
  expect(fetch.mock.calls[1][0].pathname).toBe('/api/habits/2');
});

it('corrects duration and confirms deletion from today’s focus list', async () => {
  const fetch = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal('fetch', fetch);
  const resource = { data: { total_minutes: 25, items: [{ id: 'first', started_at: '2026-11-25T10:00:00Z', duration_minutes: 25 }] }, retry: vi.fn() };
  render(<FocusDetails focus={{ minutes: 30, remaining: 1_800_000 }} resource={resource} />);
  const record = within(screen.getByRole('listitem'));
  expect(record.getByText('25 min')).toBeTruthy();
  fireEvent.click(record.getByRole('button', { name: 'Edit duration' }));
  const minutes = record.getByRole('spinbutton');
  fireEvent.change(minutes, { target: { value: '20' } });
  fireEvent.submit(minutes.form);
  await waitFor(() => expect(resource.retry).toHaveBeenCalledOnce());
  expect(fetch.mock.calls[0][0].pathname).toBe('/api/focus/first');
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ duration_minutes: 20 });
  fireEvent.click(record.getByRole('button', { name: 'Delete', exact: true }));
  expect(fetch).toHaveBeenCalledOnce();
  fireEvent.click(record.getByRole('button', { name: 'Confirm deletion' }));
  await waitFor(() => expect(resource.retry).toHaveBeenCalledTimes(2));
  expect(fetch.mock.calls[1][1].method).toBe('DELETE');
});
