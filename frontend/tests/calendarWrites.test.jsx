import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { CalendarDetails } from '../src/CalendarWidget.jsx';
import { setLocale } from '../src/i18n/messages.js';

const source = { id: 'work', name: 'Work', color: '#5856D6', writable: true, status: 'live', updated_at: '2026-12-03T15:58:00Z' };
const freshSource = { ...source, updated_at: '2026-12-03T16:01:00Z' };
const example = { id: 'event-id', source_id: source.id, source_name: source.name, color: source.color,
  title: 'Planning', writable: true, all_day: true, location: '', notes: '', date: '2026-12-03',
  start: '2026-12-03', end: '2026-12-04' };

beforeEach(() => {
  setLocale('en-US');
  vi.setSystemTime(new Date('2026-12-03T16:00:00Z'));
});
afterEach(() => vi.useRealTimers());

it.each(['POST', 'PATCH'])('shows a %s result in the returned date’s week before refresh completes', async (method) => {
  const saved = { ...example, date: '2026-12-24', start: '2026-12-24', end: '2026-12-25' };
  const fetchEvent = vi.fn(async () => Response.json(saved));
  vi.stubGlobal('fetch', fetchEvent);
  const data = { date: '2026-12-03', timezone: 'America/New_York', events: method === 'PATCH' ? [example] : [], sources: [source] };
  const retry = vi.fn();
  const view = render(<CalendarDetails resource={{ data, retry }} />);
  const button = (name) => screen.getByRole('button', { name });
  if (method === 'POST') {
    fireEvent.click(button('New event'));
    fireEvent.change(screen.getByLabelText('Title'), { target: { value: example.title } });
    fireEvent.click(screen.getByLabelText('All day'));
  } else {
    fireEvent.click(button(/Edit event.*Planning/));
  }
  fireEvent.change(screen.getByLabelText('Start date'), { target: { value: '2026-12-23' } });
  fireEvent.change(screen.getByLabelText('Last day'), { target: { value: '2026-12-23' } });
  fireEvent.click(button('Save event'));
  expect((await screen.findByRole('status')).textContent).toBe('Event saved');
  expect(fetchEvent.mock.calls[0][1].method).toBe(method);
  if (method === 'POST') expect(JSON.parse(fetchEvent.mock.calls[0][1].body).operation_id).toMatch(/^[a-f0-9-]{36}$/);
  expect(retry).toHaveBeenCalledOnce();

  const week = within(screen.getByRole('group', { name: 'Visible week' }));
  expect(week.getByRole('button', { pressed: true }).getAttribute('aria-label')).toMatch(/December 24/);
  expect(screen.getByText('Planning')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Edit event|Delete event/ })).toBeNull();
  view.rerender(<CalendarDetails resource={{ data: { ...data, events: [], sources: [freshSource] }, retry }} />);
  expect(screen.getByText('Planning')).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Edit event|Delete event/ })).toBeNull();
  fireEvent.click(button('Previous week'));
  expect(week.getByRole('button', { pressed: true }).getAttribute('aria-label')).toMatch(/December 17/);
  fireEvent.click(button('Next week'));
  expect(screen.getByText('Planning')).toBeTruthy();
  view.rerender(<CalendarDetails resource={{ data: { ...data, date: '2026-12-20', events: [saved], sources: [freshSource] }, retry }} />);
  expect(button(/Edit event.*Planning/)).toBeTruthy();
});

it('preserves a missing row’s draft and sends only its title for a subminute event', async () => {
  const event = { ...example, all_day: false, start: '2026-12-03T10:00:05Z', end: '2026-12-03T10:00:55Z' };
  const data = { date: example.date, timezone: 'UTC', events: [event], sources: [source] };
  const send = vi.fn(async () => Response.json({ detail: 'Removed' }, { status: 404 }));
  vi.stubGlobal('fetch', send);
  const view = render(<CalendarDetails resource={{ data }} />);
  fireEvent.click(screen.getByRole('button', { name: /Edit event.*Planning/ }));
  fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Updated' } });
  view.rerender(<CalendarDetails resource={{ data: { ...data, events: [] } }} />);
  expect(screen.getByLabelText('Title').value).toBe('Updated');
  fireEvent.click(screen.getByRole('button', { name: 'Save event' }));
  expect(await screen.findByText('Removed')).toBeTruthy();
  expect(JSON.parse(send.mock.calls[0][1].body)).toEqual({ title: 'Updated' });
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(screen.getByRole('button', { name: 'Next week' }).disabled).toBe(false);
});

it.each(['changed', 'deleted'])('retires an in-range save when a fresh source snapshot shows the event was %s', async (change) => {
  const saved = { ...example, title: 'Saved locally' };
  vi.stubGlobal('fetch', vi.fn(async () => Response.json(saved)));
  const data = { date: '2026-12-03', timezone: 'America/New_York', events: [example], sources: [source] };
  const retry = vi.fn();
  const view = render(<CalendarDetails resource={{ data, retry }} />);
  fireEvent.click(screen.getByRole('button', { name: /Edit event.*Planning/ }));
  fireEvent.change(screen.getByLabelText('Title'), { target: { value: saved.title } });
  fireEvent.click(screen.getByRole('button', { name: 'Save event' }));
  expect(await screen.findByText(saved.title)).toBeTruthy();

  const events = change === 'changed' ? [{ ...example, title: 'Edited on another device' }] : [];
  const show = (events, sources) => view.rerender(<CalendarDetails resource={{ data: { ...data, events, sources }, retry }} />);
  show(events, [source, { ...freshSource, id: 'another-calendar' }]);
  expect(screen.getByText(saved.title)).toBeTruthy();
  show(events, [{ ...freshSource, status: 'stale' }]);
  expect(screen.getByText(saved.title)).toBeTruthy();
  show(events, [freshSource]);
  expect(screen.queryByText(saved.title)).toBeNull();
  if (change === 'changed') expect(screen.getByText(events[0].title)).toBeTruthy();
});

it('retires a delete overlay when a newer source snapshot lists the event again', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 204 })));
  const data = { date: '2026-12-03', timezone: 'America/New_York', events: [example], sources: [source] };
  const retry = vi.fn();
  const view = render(<CalendarDetails resource={{ data, retry }} />);
  fireEvent.click(screen.getByRole('button', { name: /Delete event.*Planning/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Confirm deletion' }));
  expect(await screen.findByText('No events for this day')).toBeTruthy();
  const events = [{ ...example, title: 'Restored elsewhere' }];
  view.rerender(<CalendarDetails resource={{ data: { ...data, events, sources: [freshSource] }, retry }} />);
  expect(screen.getByText(events[0].title)).toBeTruthy();
});

it('waits for the calendar timezone before anchoring week navigation', () => {
  vi.setSystemTime(new Date('2026-12-03T04:00:00Z'));
  const view = render(<CalendarDetails resource={{ data: null }} />);
  const next = screen.getByRole('button', { name: 'Next week' });
  expect(next.disabled).toBe(true);
  fireEvent.click(next);
  view.rerender(<CalendarDetails resource={{ data: { date: '2026-12-02', timezone: 'Pacific/Honolulu', events: [], sources: [] } }} />);
  expect(next.disabled).toBe(false);
  fireEvent.click(next);
  const week = within(screen.getByRole('group', { name: 'Visible week' }));
  expect(week.getByRole('button', { pressed: true }).getAttribute('aria-label')).toMatch(/December 9/);
});

it('localizes a missing event title and saves a location-only edit', async () => {
  const data = { date: example.date, timezone: 'UTC', events: [{ ...example, title: '' }], sources: [source] };
  const send = vi.fn(async () => Response.json({ ...data.events[0], location: 'Office' }));
  vi.stubGlobal('fetch', send);
  render(<CalendarDetails resource={{ data, retry: vi.fn() }} />);
  expect(screen.getByText('Untitled event')).toBeTruthy();
  fireEvent.click(screen.getByRole('button', { name: 'Edit event Untitled event' }));
  expect(screen.getByLabelText('Title').required).toBe(false);
  fireEvent.change(screen.getByLabelText('Location'), { target: { value: 'Office' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save event' }));
  expect(await screen.findByText('Event saved')).toBeTruthy();
  expect(JSON.parse(send.mock.calls[0][1].body)).toEqual({ location: 'Office' });
});

it.each([true, false])('saves an event with notes_read_only=%s without losing its other edits', async (readOnly) => {
  const event = { ...example, notes: 'Meeting notes', notes_read_only: readOnly };
  const data = { date: example.date, timezone: 'UTC', events: [event], sources: [source] };
  const send = vi.fn(async () => Response.json({ ...event, title: 'Updated' }));
  vi.stubGlobal('fetch', send);
  render(<CalendarDetails resource={{ data, retry: vi.fn() }} />);
  fireEvent.click(screen.getByRole('button', { name: /Edit event.*Planning/ }));
  const notes = screen.getByLabelText('Notes');
  expect(notes.value).toBe(event.notes);
  expect(notes.readOnly).toBe(readOnly);
  if (readOnly) expect(document.getElementById(notes.getAttribute('aria-describedby')).textContent).toBeTruthy();
  fireEvent.change(notes, { target: { value: 'Replacement' } });
  fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Updated' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save event' }));
  expect(await screen.findByText('Event saved')).toBeTruthy();
  expect(JSON.parse(send.mock.calls[0][1].body)).toEqual(readOnly
    ? { title: 'Updated' } : { title: 'Updated', notes: 'Replacement' });
});

it('reuses a create operation ID after an ambiguous response and changes it for an edited draft', async () => {
  const ids = [];
  vi.stubGlobal('fetch', vi.fn(async (_url, options) => {
    ids.push(JSON.parse(options.body).operation_id);
    return Response.json({ detail: 'Try again' }, { status: 502 });
  }));
  const data = { date: example.date, timezone: 'UTC', events: [], sources: [source] };
  render(<CalendarDetails resource={{ data }} />);
  fireEvent.click(screen.getByRole('button', { name: 'New event' }));
  const title = screen.getByLabelText('Title');
  fireEvent.change(title, { target: { value: 'First' } });
  const save = screen.getByRole('button', { name: 'Save event' });
  for (const name of ['First', 'First', 'Second']) {
    fireEvent.change(title, { target: { value: name } });
    fireEvent.click(save);
    await screen.findByText('Try again');
  }
  expect(ids).toHaveLength(3);
  expect(ids[1]).toBe(ids[0]);
  expect(ids[2]).not.toBe(ids[0]);
});
