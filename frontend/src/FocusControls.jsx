import { t } from './i18n/messages.js';
import { useEffect, useState } from 'react';
import { AlertCircle } from 'lucide-react';
import { Button, Segmented } from './ui.jsx';
import { focusClock, presets, validFocusMinutes } from './useFocusTimer.js';
import { request, sendJson } from './api.js';
import { time } from './format.js';

const focusChoices = [...presets.map((minutes) => ({ value: minutes, get label() { return t('{p1} 分钟', { p1: minutes }); } })),
  { value: 'custom', get label() { return t('自定义'); } }];

function FocusHistory({ resource, offline }) {
  const [edit, setEdit] = useState(null);
  const [confirm, setConfirm] = useState(null);
  const [saving, setBusy] = useState(false);
  const busy = saving || offline;
  const [error, setError] = useState('');
  const items = resource.data?.items ?? [];
  const valid = validFocusMinutes(Number(edit?.minutes)) && /^\d+$/.test(edit?.minutes);

  async function change(action) {
    setBusy(true);
    setError('');
    try {
      await action();
      setEdit(null);
      setConfirm(null);
      resource.retry();
    } catch (failure) { setError(failure.message); }
    finally { setBusy(false); }
  }

  return <section className="widget-detail-stack">
    <h3>{t('今天的专注记录')}</h3>
    {error && <p role="alert" className="feedback error">{error}</p>}
    {items.length ? <ul className="widget-detail-stack">{items.map((item) => {
      const path = `/api/focus/${item.id}`;
      const start = item.started_at ?? Date.parse(item.completed_at) - item.duration_minutes * 60_000;
      return <li key={item.id} className="widget-list-row widget-detail-stack">
        {item.label && <strong>{item.label}</strong>}
        <div className="settings-row numeric"><time dateTime={typeof start === 'string' ? start : undefined}>{time(start)}</time>
          <span>{t('{p1} 分钟', { p1: item.duration_minutes })}</span></div>
        {edit?.id === item.id ? <form className="widget-inline-form life-inline-edit" onSubmit={(event) => {
          event.preventDefault();
          if (!busy && valid) change(() => sendJson('PATCH', path, { duration_minutes: Number(edit.minutes) }));
        }}>
          <input autoFocus type="number" inputMode="numeric" min="1" max="180" step="1" disabled={busy}
            aria-label={t('专注时长（分钟）')} value={edit.minutes} onChange={(event) => setEdit({ ...edit, minutes: event.target.value })}
            onKeyDown={(event) => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); setEdit(null); } }} />
          <Button type="submit" disabled={busy || !valid || Number(edit.minutes) === item.duration_minutes}>{t('保存')}</Button>
          <Button disabled={busy} onClick={() => setEdit(null)}>{t('取消')}</Button>
        </form> : <div className="widget-actions">{confirm === item.id ? <>
          <Button disabled={busy} onClick={() => change(() => request(path, { method: 'DELETE' }))}>{t('确认删除')}</Button>
          <Button disabled={busy} onClick={() => setConfirm(null)}>{t('取消')}</Button>
        </> : <>
          <Button disabled={busy} onClick={() => { setConfirm(null); setEdit({ id: item.id, minutes: String(item.duration_minutes) }); }}>
            {t('修改时长')}
          </Button>
          <Button disabled={busy} onClick={() => { setEdit(null); setConfirm(item.id); }}>{t('删除')}</Button>
        </>}</div>}
      </li>;
    })}</ul> : <p className="muted">{t('今天暂无专注记录')}</p>}
  </section>;
}

export function calendarGap(calendar, now = Date.now()) {
  if (!calendar?.timezone || !calendar.events?.length) return null;
  const day = new Intl.DateTimeFormat('en-CA', { timeZone: calendar.timezone });
  const today = day.format(now);
  const upcoming = calendar.events.filter((event) => !event.all_day && Date.parse(event.start) > now
    && day.format(Date.parse(event.start)) === today);
  const next = upcoming.reduce((first, event) => !first || Date.parse(event.start) < Date.parse(first.start) ? event : first, null);
  if (!next) return null;
  if (!calendar.sources?.some((source) => source.id === next.source_id)
    || !calendar.sources.every((source) => Date.parse(source.updated_at) >= now - 30 * 60000)) return null;
  const gap = (Date.parse(next.start) - now) / 60000;
  if (gap < 10) return null;
  return { minutes: Math.min(120, Math.floor((gap - 5) / 5) * 5), title: Array.from(next.title || '').slice(0, 500).join('') };
}

export function FocusDetails({ calendar, focus, resource }) {
  const [custom, setCustom] = useState(() => !presets.includes(focus.minutes));
  const [draft, setDraft] = useState(() => String(focus.minutes));
  const active = focus.running || focus.paused || focus.finishing;
  const unavailable = focus.unsynced || focus.busy || focus.finishing;
  const locked = active || unavailable;
  const suggestion = !active && calendarGap(calendar);
  const showCustom = active ? !presets.includes(focus.minutes) : custom;
  useEffect(() => {
    if (active) {
      setCustom(!presets.includes(focus.minutes));
      setDraft(String(focus.minutes));
    }
  }, [active, focus.minutes]);
  const valid = validFocusMinutes(Number(draft)) && /^\d+$/.test(draft);
  return <div className="widget-detail-stack focus-detail">
    <Segmented id="focus-presets" label={t('专注时长')} options={focusChoices} value={showCustom ? 'custom' : focus.minutes}
      onChange={(choice) => {
        setCustom(choice === 'custom');
        if (choice === 'custom') setDraft(String(focus.minutes));
        else focus.reset(choice);
      }} disabled={locked} />
    {suggestion && <Button className="quiet-button" disabled={unavailable} onClick={() => {
      const gap = calendarGap(calendar);
      if (!gap) return;
      setCustom(!presets.includes(gap.minutes));
      setDraft(String(gap.minutes));
      focus.control('start', gap.minutes, t('{title} 之前', { title: gap.title }));
    }}>{t('到下个日程前专注 · {N} 分钟', { N: suggestion.minutes })}</Button>}
    {focus.label && <p className="muted">{focus.label}</p>}
    {showCustom && <div className="widget-form"><label>{t('自定义时长（分钟）')}<input type="number" className="numeric" min="1" max="180" step="1" inputMode="numeric" value={active ? focus.minutes : draft} disabled={locked}
        aria-invalid={!valid} aria-describedby={!valid ? 'focus-duration-error' : undefined}
        onChange={(event) => {
          const value = event.target.value;
          setDraft(value);
          if (/^\d+$/.test(value) && validFocusMinutes(Number(value))) focus.reset(Number(value));
        }} /></label>
      {!valid && <p className="feedback error" id="focus-duration-error">{t('请输入 1～180 分钟的整数。')}</p>}
    </div>}
    <div className="focus-clock numeric" aria-label={t('剩余时间')} role="timer">{focusClock(focus.remaining)}</div>
    {focus.unsynced && <p className="muted" role="status">{t('未同步')} <Button onClick={focus.retry}>{t('重试')}</Button></p>}
    {focus.migrationPending && !focus.unsynced && <p role="status">
      <Button className="quiet-button" onClick={focus.retryMigration}>{t('旧计时尚未同步 · 重试')}</Button>
    </p>}
    <div className="widget-actions"><Button disabled={unavailable || (!active && custom && !valid)} onClick={focus.toggle}>{focus.running ? t('暂停') : focus.paused ? t('继续') : t('开始专注')}</Button>
      {active && <Button disabled={unavailable || focus.minutes > 175} onClick={() => focus.control('extend', 5)}>{t('延长 5 分钟')}</Button>}
      <Button disabled={unavailable} onClick={() => { focus.reset(); setDraft(String(focus.minutes)); }}>{t('重置')}</Button></div>
    <p className="muted numeric">{t('今日累计')}{resource.data?.total_minutes ?? '—'}{t('分钟')}</p>
    <FocusHistory resource={resource} offline={focus.unsynced} />
    {resource.error && <p className="feedback error focus-feedback" role="alert"><AlertCircle size={16} />{resource.error}</p>}
  </div>;
}
