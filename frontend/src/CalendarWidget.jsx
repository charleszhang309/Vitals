import { localizedDate, t } from './i18n/messages.js';
import { useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, Plus, RefreshCw } from 'lucide-react';
import { randomId } from './randomId.js';
import { request, sendJson } from './api.js';
import { Button, IconButton, Modal } from './ui.jsx';

const endpoint = '/api/calendar/events';
// The event list covers today and the next 14 days in the calendar's time zone.
const synchronizedDays = 15;
const timeZoneOptions = { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
const weekday = localizedDate({ weekday: 'short', timeZone: 'UTC' });
const namedDate = localizedDate({ month: 'long', day: 'numeric', weekday: 'long', timeZone: 'UTC' });
const monthName = localizedDate({ month: 'short', timeZone: 'UTC' });
const monthDay = localizedDate({ month: 'short', day: 'numeric', timeZone: 'UTC' });
const clockOptions = { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };

function localParts(instant, timeZone) {
  const parts = new Intl.DateTimeFormat('en-CA', { ...timeZoneOptions, timeZone }).formatToParts(new Date(instant));
  return Object.fromEntries(parts.filter(({ type }) => type !== 'literal').map(({ type, value }) => [type, value]));
}

function localDateTime(instant, zone) {
  const { year, month, day, hour, minute } = localParts(instant, zone);
  return `${year}-${month}-${day}T${hour}:${minute}`;
}

function calendarDate(value, zone) {
  return value.length === 10 ? value : localDateTime(value, zone).slice(0, 10);
}

function dayAfter(day, offset = 1) {
  return new Date(Date.parse(`${day}T00:00:00Z`) + offset * 86_400_000).toISOString().slice(0, 10);
}

function eventDays(event, zone) {
  const first = calendarDate(event.start, zone);
  // The end of an all-day or overnight event is exclusive.
  const last = event.all_day ? dayAfter(event.end, -1)
    : localDateTime(Math.max(Date.parse(event.start), Date.parse(event.end) - 1), zone).slice(0, 10);
  return [first, last];
}

function inListRange(event, data) {
  if (!data?.date) return false;
  const [first, last] = eventDays(event, data.timezone);
  return last >= data.date && first < dayAfter(data.date, synchronizedDays);
}

function eventsOn(events, dates, zone) {
  const groups = new Map(dates.map((day) => [day, []]));
  for (const event of events) {
    const [first, last] = eventDays(event, zone);
    for (const [day, items] of groups) {
      if (first <= day && day <= last) items.push(event);
    }
  }
  return groups;
}

function relativeDay(day, today) {
  if (day === today) return t('今天');
  if (day === dayAfter(today)) return t('明天');
  return monthDay.format(new Date(day));
}

function instantFor(value, zone) {
  const wall = Date.parse(`${value}Z`);
  if (!Number.isFinite(wall)) throw new Error(t('请选择有效的起止时间'));
  let estimate = wall;
  for (let iteration = 0; iteration < 3; iteration += 1) {
    const shifted = Date.parse(`${localDateTime(estimate, zone)}Z`);
    estimate += wall - shifted;
  }
  if (localDateTime(estimate, zone) !== value) throw new Error(t('所选时间在夏令时切换时不存在'));
  return new Date(estimate).toISOString();
}

function eventTime(event, zone) {
  if (event.all_day) return event.end === dayAfter(event.start) ? t('全天')
    : t('全天 · 至 {p1}', { p1: monthDay.format(new Date(dayAfter(event.end, -1))) });
  const clock = localizedDate({ ...clockOptions, timeZone: zone });
  const endFormat = calendarDate(event.start, zone) === calendarDate(event.end, zone) ? clock
    : localizedDate({ ...clockOptions, month: 'short', day: 'numeric', timeZone: zone });
  return `${clock.format(Date.parse(event.start))}–${endFormat.format(Date.parse(event.end))}`;
}

function eventPath(event) {
  return `${endpoint}/${encodeURIComponent(event.source_id)}/${encodeURIComponent(event.id)}`;
}

function Dot({ color }) {
  return <span className="calendar-source-dot" style={{ backgroundColor: color }} aria-hidden="true" />;
}

export function nextCalendarEvent(data, now) {
  if (!data?.events?.length) return null;
  const zone = data.timezone;
  const today = calendarDate(new Date(now).toISOString(), zone);
  const todayEvents = data.events.filter((event) => {
    const [first, last] = eventDays(event, zone);
    return first <= today && today <= last &&
      (event.all_day || Math.max(Date.parse(event.end), Date.parse(event.start) + 1) > now);
  });
  const upcoming = todayEvents.filter((event) => !event.all_day && Date.parse(event.start) > now)
    .sort((a, b) => Date.parse(a.start) - Date.parse(b.start));
  const event = upcoming[0] ?? todayEvents[0];
  if (!event) return null;
  const time = event.all_day ? t('全天') : Date.parse(event.start) <= now ? t('进行中')
    : localizedDate({ ...clockOptions, timeZone: zone }).format(Date.parse(event.start));
  return { title: event.title || t('未命名日程'), time };
}

export function CalendarPreview({ resource, wide }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 20_000);
    return () => window.clearInterval(timer);
  }, []);
  const { data, error } = resource;
  const zone = data?.timezone;
  const clock = localizedDate({ ...clockOptions, timeZone: zone });
  const today = localDateTime(now, zone).slice(0, 10);
  const date = new Date(today);
  const limit = dayAfter(today, 7);
  const sources = data?.sources ?? [];
  const remaining = (data?.events ?? []).filter((item) => calendarDate(item.start, zone) < limit && (
    item.all_day ? item.end > today : Math.max(Date.parse(item.end), Date.parse(item.start) + 1) > now
  ));
  const next = remaining.find((item) => item.all_day ? item.start >= today : Date.parse(item.start) > now) ?? remaining[0];
  const unavailable = error || (sources.length > 0 && !sources.some((source) => ['live', 'stale'].includes(source.status)));
  const upcoming = next ? remaining.slice(remaining.indexOf(next), remaining.indexOf(next) + (wide ? 4 : 1)) : [];
  return <div className={wide ? 'preview-split calendar-preview-split' : 'calendar-preview'}>
    <time className="calendar-preview-date" dateTime={today} aria-label={namedDate.format(date)}>
      <span>{weekday.format(date)}</span>
      <strong className="numeric">{date.getUTCDate()}</strong>
      <small className="numeric">{monthName.format(date)}</small>
    </time>
    {upcoming.length ? <ul className={wide ? 'preview-secondary calendar-preview-events' : 'calendar-preview-events'}
      aria-label={t('近期日程')}>{upcoming.map((item) => {
      const eventDay = calendarDate(item.start, zone);
      const eventStart = item.all_day ? t('全天') : clock.format(Date.parse(item.start));
      const starts = eventDay < today || (!item.all_day && Date.parse(item.start) <= now)
        ? t('进行中') : `${relativeDay(eventDay, today)} ${eventStart}`;
      return <li className="calendar-preview-event" key={`${item.source_id}-${item.id}-${item.start}`}>
        <p className="widget-muted numeric widget-truncate" title={starts}>{starts}</p>
        <p className="calendar-preview-title"><Dot color={item.color} /><strong className="widget-truncate" title={item.title || t('未命名日程')}>{item.title || t('未命名日程')}</strong></p>
      </li>;
    })}</ul> : <div className={wide ? 'preview-secondary' : 'calendar-preview-event'}><p className="widget-muted">
      {unavailable ? t('日历暂不可用') : data ? t('近期暂无日程') : t('正在读取日历…')}</p></div>}
  </div>;
}

function eventFields(event, data, day) {
  const zone = data.timezone;
  if (event) return {
    source_id: event.source_id, title: event.title, all_day: event.all_day, location: event.location, notes: event.notes,
    start: event.all_day ? event.start : localDateTime(event.start, zone),
    end: event.all_day ? dayAfter(event.end, -1) : localDateTime(event.end, zone),
  };
  const now = Date.now();
  const currentDay = localDateTime(now, zone).slice(0, 10);
  return { source_id: (data?.sources ?? []).find((source) => source.writable)?.id ?? '', title: '', all_day: false, location: '', notes: '',
    start: day === currentDay ? localDateTime(now, zone) : `${day}T09:00`,
    end: day === currentDay ? localDateTime(now + 3_600_000, zone) : `${day}T10:00` };
}

function CalendarForm({ event, data, day, onSave, onCancel, busy, savingError }) {
  const [fields, setFields] = useState(() => eventFields(event, data, day));
  const [error, setError] = useState('');
  const notesReadOnly = Boolean(event?.notes_read_only);
  const zone = data.timezone;
  const set = (key, value) => setFields((current) => ({ ...current, [key]: value }));
  function toggleDay(allDay) {
    setFields((current) => ({ ...current, all_day: allDay,
      start: allDay ? current.start.slice(0, 10) : `${current.start}T09:00`,
      end: allDay ? current.end.slice(0, 10) : `${current.end}T10:00` }));
  }
  async function submit(submission) {
    submission.preventDefault();
    setError('');
    try {
      const { start, end, all_day, ...payload } = fields;
      const original = event && eventFields(event, data);
      if (!original || all_day !== original.all_day || start !== original.start || end !== original.end) {
        payload.all_day = all_day;
        payload.start = all_day ? start : instantFor(start, zone);
        payload.end = all_day ? dayAfter(end) : instantFor(end, zone);
        if (payload.end <= payload.start) throw new Error(t('结束时间须晚于开始时间'));
      }
      if (event) {
        delete payload.source_id;
        if (notesReadOnly) delete payload.notes;
        for (const key of ['title', 'location', 'notes']) if (payload[key] === event[key]) delete payload[key];
      }
      await onSave(payload);
    } catch (failure) { setError(failure.message); }
  }
  const type = fields.all_day ? 'date' : 'datetime-local';
  return <form className="widget-form" onSubmit={submit}>
    <h3>{event ? t('编辑日程') : t('新建日程')}</h3>
    {!event && <label>{t('日历')}<select required value={fields.source_id} onChange={(change) => set('source_id', change.target.value)}>
      {(data?.sources ?? []).filter((source) => source.writable).map((source) => <option key={source.id} value={source.id}>{source.name}</option>)}
    </select></label>}
    <label>{t('标题')}<input required={!event || Boolean(event.title)} maxLength={300} value={fields.title} onChange={(change) => set('title', change.target.value)} /></label>
    <label className="widget-checkbox"><input type="checkbox" checked={fields.all_day} onChange={(change) => toggleDay(change.target.checked)} />{t('全天')}</label>
    <div className="widget-form-pair"><label>{fields.all_day ? t('开始日期') : t('开始时间')}<input required type={type} value={fields.start} onChange={(change) => set('start', change.target.value)} /></label>
      <label>{fields.all_day ? t('最后一天') : t('结束时间')}<input required type={type} value={fields.end} onChange={(change) => set('end', change.target.value)} /></label></div>
    {!fields.all_day && <p className="muted">{t('时区 · {p1}', { p1: zone })}</p>}
    <label>{t('地点')}<input maxLength={500} value={fields.location} onChange={(change) => set('location', change.target.value)} /></label>
    <label>{t('备注')}<textarea rows={3} maxLength={8000} value={fields.notes} readOnly={notesReadOnly}
      aria-describedby={notesReadOnly ? 'calendar-notes-preview' : undefined} onChange={(change) => set('notes', change.target.value)} /></label>
    {notesReadOnly && <p className="muted" id="calendar-notes-preview">{t('备注仅供预览，请在原日历中编辑。')}</p>}
    {(error || savingError) && <p className="feedback error" role="alert">{error || savingError}</p>}
    <div className="widget-actions"><Button type="submit" disabled={busy}>{busy ? t('正在保存…') : t('保存日程')}</Button><Button onClick={onCancel} disabled={busy}>{t('取消')}</Button></div>
  </form>;
}

export function CalendarDetails({ resource, onClose }) {
  const { data, error, replace, retry } = resource;
  const sources = data?.sources ?? [];
  const latestData = useRef(data);
  latestData.current = data;
  const [windowStart, setWindowStart] = useState(null);
  const [selectedDay, setSelectedDay] = useState(null);
  const [writes, setWrites] = useState(() => new Map());
  const [editing, setEditing] = useState(null);
  const createAttempt = useRef(null);
  const [confirm, setConfirm] = useState(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    if (!data?.events) return;
    const listed = new Set(data.events.map(eventPath));
    const snapshots = new Map((data.sources ?? []).map((source) => [source.id, source]));
    setWrites((current) => {
      const pending = new Map([...current].filter(([key, write]) => {
        const source = snapshots.get(write.event.source_id);
        const updatedAt = Date.parse(source?.updated_at);
        const fresh = source?.status === 'live' && updatedAt > write.updatedAt;
        return !fresh || (!listed.has(key) && !inListRange(write.event, data));
      }));
      return pending.size === current.size ? current : pending;
    });
  }, [data]);

  async function change(action) {
    setBusy(true);
    setFailure('');
    setNotice('');
    try { await action(); }
    catch (problem) { setFailure(problem.message); }
    finally { setBusy(false); }
  }
  function open(event) {
    createAttempt.current = null;
    setFailure(''); setNotice(''); setConfirm(null); setEditing({ event, data });
  }
  const today = localDateTime(Date.now(), data?.timezone).slice(0, 10);
  const firstDay = windowStart ?? today;
  const days = Array.from({ length: 7 }, (_, index) => dayAfter(firstDay, index));
  const listed = new Map((data?.events ?? []).map((event) => [eventPath(event), event]));
  const visible = new Map(listed);
  for (const [key, { event, deleted }] of writes) {
    if (!deleted) visible.set(key, event);
    else visible.delete(key);
  }
  const events = [...visible.values()];
  if (writes.size) events.sort((left, right) => Date.parse(left.start) - Date.parse(right.start));
  const groups = eventsOn(events, days, data?.timezone);
  const day = groups.has(selectedDay) ? selectedDay : firstDay;
  const items = groups.get(day);
  const outsideSync = data?.date && (day < data.date || day >= dayAfter(data.date, synchronizedDays));
  const navigationDisabled = busy || Boolean(editing) || !data?.timezone;

  function navigate(offset) {
    setWindowStart(dayAfter(firstDay, offset));
    setSelectedDay(dayAfter(day, offset));
    setConfirm(null);
    setFailure('');
    setNotice('');
  }

  function sourceUpdatedAt(event) {
    const at = Date.parse(latestData.current?.sources?.find((source) => source.id === event.source_id)?.updated_at);
    return Number.isFinite(at) ? at : -Infinity;
  }

  function saveEvent(payload, event) {
    return change(async () => {
      let body = payload;
      if (!event) {
        const signature = JSON.stringify(payload);
        if (createAttempt.current?.signature !== signature) createAttempt.current = { signature, id: randomId() };
        body = { ...payload, operation_id: createAttempt.current.id };
      }
      const saved = await sendJson(event ? 'PATCH' : 'POST', event ? eventPath(event) : endpoint, body);
      const date = saved.date ?? calendarDate(saved.start, data.timezone);
      const updatedAt = sourceUpdatedAt(saved);
      setWrites((current) => {
        const next = new Map(current);
        if (event && eventPath(event) !== eventPath(saved)) next.set(eventPath(event), { event, deleted: true, updatedAt });
        return next.set(eventPath(saved), { event: saved, updatedAt });
      });
      if (!groups.has(date)) {
        const offset = (Date.parse(date) - Date.parse(firstDay)) / 86_400_000;
        setWindowStart(dayAfter(firstDay, Math.floor(offset / 7) * 7));
      }
      setSelectedDay(date);
      setEditing(null);
      setNotice(t('日程已保存'));
      retry();
    });
  }

  function deleteEvent(event) {
    return change(async () => {
      await request(eventPath(event), { method: 'DELETE' });
      const updatedAt = sourceUpdatedAt(event);
      setWrites((current) => new Map(current).set(eventPath(event), { event, deleted: true, updatedAt }));
      setConfirm(null);
      retry();
    });
  }

  const headerActions = <>
    <IconButton label={t('上一周')} disabled={navigationDisabled} onClick={() => navigate(-7)}><ChevronLeft size={17} /></IconButton>
    <IconButton label={t('下一周')} disabled={navigationDisabled} onClick={() => navigate(7)}><ChevronRight size={17} /></IconButton>
    <IconButton label={t('刷新同步')} disabled={busy || Boolean(editing)}
      onClick={() => change(async () => replace(await request(`${endpoint}?refresh=1`)))}><RefreshCw size={17} /></IconButton>
    <IconButton label={t('新建日程')} disabled={busy || Boolean(editing) || !sources.some((source) => source.writable)}
      onClick={() => open(null)}><Plus size={19} /></IconButton>
  </>;
  return <Modal id="overview-calendar" title={t('日历')} className="detail-dialog overview-dialog calendar-dialog" onClose={onClose} headerActions={headerActions}>
    <div className="widget-detail-stack">
      <div className="calendar-week" role="group" aria-label={t('显示的 7 天')}>
        {days.map((date) => {
          const instant = new Date(date);
          const count = groups.get(date).length;
          return <Button className="calendar-day" key={date} disabled={navigationDisabled}
            aria-pressed={date === day} aria-current={date === today ? 'date' : undefined}
            aria-label={`${namedDate.format(instant)} · ${count ? t('{p1} 项日程', { p1: count }) : t('暂无日程')}`}
            onClick={() => { setSelectedDay(date); setConfirm(null); setFailure(''); setNotice(''); }}>
            <span>{weekday.format(instant)}</span><strong className="numeric">{instant.getUTCDate()}</strong>
            <i className={count ? 'has-events' : ''} aria-hidden="true" />
          </Button>;
        })}
      </div>
      {sources.length > 0 && <ul className="calendar-sources" aria-label={t('日历来源')}>{sources.map((source) => <li key={source.id}><Dot color={source.color} />{source.name}{!source.writable && t(' · 只读')}{source.status === 'stale' && t(' · 缓存')}{source.status === 'unavailable' && t(' · 暂不可用')}</li>)}</ul>}
      {editing && <CalendarForm event={editing.event} data={editing.data} day={day} busy={busy} savingError={failure} onCancel={() => setEditing(null)}
        onSave={(payload) => saveEvent(payload, editing.event)} />}
      {!editing && (failure || error) && <p className="feedback error" role="alert">{failure || error}</p>}
      {notice && <p className="feedback" role="status">{notice}</p>}
      <section className="widget-detail-stack calendar-group" aria-labelledby="calendar-day-heading">
        <h3 id="calendar-day-heading">{relativeDay(day, today)}</h3>
        {!items.length && <p className="section-empty">{!data ? (error ? t('日历暂不可用') : t('正在读取日程…'))
          : !sources.length ? t('请在服务端配置日历来源。') : outsideSync ? t('这一天不在日历同步范围内。') : t('当天暂无日程')}</p>}
        {items.map((event) => {
          const key = eventPath(event);
          if (editing?.event && eventPath(editing.event) === key) return null;
          const canWrite = event.writable && listed.has(key) && (!writes.has(key) || inListRange(event, data));
          return <article className="widget-list-row calendar-event" key={key}>
              <div className="calendar-event-title"><Dot color={event.color} /><strong>{event.title || t('未命名日程')}</strong></div>
              <p className="muted numeric">{eventTime(event, data.timezone)} · {event.source_name}{event.location && ` · ${event.location}`}</p>
              {event.notes && <p className="calendar-notes">{event.notes}</p>}
              {canWrite && <div className="widget-actions">{confirm === key ? <>
                <Button disabled={busy} onClick={() => deleteEvent(event)}>{t('确认删除')}</Button>
                <Button disabled={busy} onClick={() => setConfirm(null)}>{t('取消')}</Button>
              </> : <><Button disabled={busy || Boolean(editing)} aria-label={t('编辑日程 {p1}', { p1: event.title || t('未命名日程') })} onClick={() => open(event)}>{t('编辑')}</Button>
                <Button disabled={busy || Boolean(editing)} aria-label={t('删除日程 {p1}', { p1: event.title || t('未命名日程') })} onClick={() => setConfirm(key)}>{t('删除')}</Button></>}</div>}
          </article>;
        })}
      </section>
    </div>
  </Modal>;
}
