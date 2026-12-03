import { fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { CalendarDetails } from '../src/CalendarWidget.jsx';
import { setLocale } from '../src/i18n/messages.js';

const source = { id: 'work', name: 'Work', color: '#5856D6', writable: true, status: 'live' };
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
  expect(retry).toHaveBeenCalledOnce();

  const week = within(screen.getByRole('group', { name: 'Visible week' }));
  expect(week.getByRole('button', { pressed: true }).getAttribute('aria-label')).toMatch(/December 24/);
  expect(screen.getByText('Planning')).toBeTruthy();
  view.rerender(<CalendarDetails resource={{ data: { ...data, events: [] }, retry }} />);
  expect(screen.getByText('Planning')).toBeTruthy();
  fireEvent.click(button('Previous week'));
  expect(week.getByRole('button', { pressed: true }).getAttribute('aria-label')).toMatch(/December 17/);
  fireEvent.click(button('Next week'));
  expect(screen.getByText('Planning')).toBeTruthy();
});
