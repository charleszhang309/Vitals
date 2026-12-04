import { t } from './i18n/messages.js';
import { useState } from 'react';
import { AlertCircle } from 'lucide-react';
import { Button, Segmented } from './ui.jsx';
import { focusClock, presets, validFocusMinutes } from './useFocusTimer.js';
import { request, sendJson } from './api.js';
import { time } from './format.js';

const focusChoices = [...presets.map((minutes) => ({ value: minutes, get label() { return t('{p1} 分钟', { p1: minutes }); } })),
  { value: 'custom', get label() { return t('自定义'); } }];

function FocusHistory({ resource }) {
  const [edit, setEdit] = useState(null);
  const [confirm, setConfirm] = useState(null);
  const [busy, setBusy] = useState(false);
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

export function FocusDetails({ focus, resource }) {
  const [custom, setCustom] = useState(() => !presets.includes(focus.minutes));
  const [draft, setDraft] = useState(() => String(focus.minutes));
  const locked = focus.running || focus.paused || focus.finishing;
  const valid = validFocusMinutes(Number(draft)) && /^\d+$/.test(draft);
  return <div className="widget-detail-stack focus-detail">
    <Segmented id="focus-presets" label={t('专注时长')} options={focusChoices} value={custom ? 'custom' : focus.minutes}
      onChange={(choice) => {
        setCustom(choice === 'custom');
        if (choice === 'custom') setDraft(String(focus.minutes));
        else focus.reset(choice);
      }} disabled={locked} />
    {custom && <div className="widget-form"><label>{t('自定义时长（分钟）')}<input type="number" className="numeric" min="1" max="180" step="1" inputMode="numeric" value={draft} disabled={locked}
        aria-invalid={!valid} aria-describedby={!valid ? 'focus-duration-error' : undefined}
        onChange={(event) => {
          const value = event.target.value;
          setDraft(value);
          if (/^\d+$/.test(value) && validFocusMinutes(Number(value))) focus.reset(Number(value));
        }} /></label>
      {!valid && <p className="feedback error" id="focus-duration-error">{t('请输入 1～180 分钟的整数。')}</p>}
    </div>}
    <div className="focus-clock numeric" aria-label={t('剩余时间')} role="timer">{focusClock(focus.remaining)}</div>
    <div className="widget-actions"><Button disabled={focus.finishing || (custom && !valid)} onClick={focus.toggle}>{focus.running ? t('暂停') : focus.paused ? t('继续') : t('开始专注')}</Button>
      <Button disabled={focus.finishing} onClick={() => { focus.reset(); setDraft(String(focus.minutes)); }}>{t('重置')}</Button></div>
    <p className="muted numeric">{t('今日累计')}{resource.data?.total_minutes ?? '—'}{t('分钟')}</p>
    <FocusHistory resource={resource} />
    {resource.error && <p className="feedback error focus-feedback" role="alert"><AlertCircle size={16} />{resource.error}</p>}
  </div>;
}
