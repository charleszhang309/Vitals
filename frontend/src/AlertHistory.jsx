import { useCallback, useEffect, useRef, useState } from 'react';
import { BatteryLow, HardDrive, Thermometer } from 'lucide-react';
import { request } from './api.js';
import { localizedDate, t } from './i18n/messages.js';
import { Button, Modal } from './ui.jsx';
import AlertContext from './AlertContext.jsx';
import { groupAlertHistory } from './alertHelpers.js';
import './alerts.css';

const HISTORY = '/api/alerts';
const calendarDate = localizedDate({ dateStyle: 'medium' });
const clockTime = localizedDate({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const kinds = {
  cpu_temperature: [Thermometer, 'red'],
  gpu_temperature: [Thermometer, 'red'],
  disk_space: [HardDrive, 'amber'],
  peripheral_battery: [BatteryLow, 'amber'],
};

function AlertRow({ item, onContext }) {
  const [Icon, tone] = kinds[item.kind];
  return <li className="alert-history-row">
    <span className="alert-history-icon" data-tone={tone}><Icon size={16} aria-hidden="true" /></span>
    <div className="alert-history-copy"><strong>{t(item.title)}</strong><p className="muted">{t(item.message)}</p></div>
    <time className="numeric muted" dateTime={item.created_at}>{clockTime.format(new Date(item.created_at))}</time>
    <Button className="quiet-button" onClick={() => onContext(item)}>{t('查看前后')}</Button>
  </li>;
}

export default function AlertHistory({ refreshSignal, history = [] }) {
  const [context, setContext] = useState(null);
  const [items, setItems] = useState(null);
  const [loadError, setLoadError] = useState('');
  const [clearError, setClearError] = useState('');
  const [confirm, setConfirm] = useState(false);
  const [clearing, setClearing] = useState(false);
  const read = useRef(null);
  const writing = useRef(false);
  const lastAttempt = useRef(-Infinity);

  const refresh = useCallback(async (manual = false) => {
    const now = performance.now();
    if (document.hidden || read.current || writing.current || (!manual && now - lastAttempt.current < 60_000)) return;
    setLoadError('');
    const controller = new AbortController();
    read.current = controller;
    lastAttempt.current = now;
    try {
      const result = await request(`${HISTORY}?days=7&limit=20`, { signal: controller.signal });
      if (!controller.signal.aborted) { setItems(result.items); setLoadError(''); }
    } catch (failure) {
      if (!controller.signal.aborted) setLoadError(failure.message);
    } finally {
      if (read.current === controller) read.current = null;
    }
  }, []);

  useEffect(() => {
    const onVisibilityChange = () => refresh();
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      read.current?.abort();
      read.current = null;
      lastAttempt.current = -Infinity;
    };
  }, [refresh]);

  useEffect(() => {
    // Reuse the Monitor's existing device refresh as the only periodic trigger.
    void refresh();
  }, [refresh, refreshSignal]);

  async function clear() {
    if (writing.current) return;
    writing.current = true;
    setClearing(true);
    setClearError('');
    read.current?.abort();
    try {
      await request(HISTORY, { method: 'DELETE' });
      setItems([]);
      setLoadError('');
      setConfirm(false);
    } catch (failure) {
      setClearError(failure.message);
    } finally {
      writing.current = false;
      setClearing(false);
    }
  }

  const groups = groupAlertHistory((items ?? []).filter((item) => Object.hasOwn(kinds, item.kind)));
  return <section className="surface panel alert-history" aria-labelledby="alert-history-heading">
    <div className="panel-header">
      <h2 id="alert-history-heading">{t('最近告警')}</h2>
      <Button className="quiet-button" aria-haspopup="dialog" disabled={!items?.length || clearing} onClick={() => {
        setClearError('');
        setConfirm(true);
      }}>{t('清空')}</Button>
    </div>
    {loadError && <p className="feedback error" role="alert">{loadError}
      <Button disabled={clearing} onClick={() => refresh(true)}>{t('重试')}</Button>
    </p>}
    {!loadError && !groups.length && <p className="muted section-empty">
      {items === null ? t('正在读取…') : t('最近 7 天没有告警')}
    </p>}
    {groups.map(({ day, date, relative, items: rows }) => <div className="alert-history-day" key={day}>
      <h3 className="muted">{relative === 'today' ? t('今天') : relative === 'yesterday' ? t('昨天') : calendarDate.format(date)}</h3>
      <ul>{rows.map((item) => <AlertRow key={item.id} item={item} onContext={setContext} />)}</ul>
    </div>)}
    {context && <AlertContext item={context} history={history} onClose={() => setContext(null)} />}
    {confirm && <Modal id="confirm-clear-alerts" title={t('清空告警历史')}
      onClose={() => { if (!writing.current) setConfirm(false); }}>
      <p>{t('清空告警历史？此操作无法撤销。')}</p>
      {clearError && <p className="feedback error" role="alert">{clearError}</p>}
      <div className="quick-confirm-actions">
        <Button disabled={clearing} onClick={() => setConfirm(false)}>{t('取消')}</Button>
        <Button className="primary-button danger-button" disabled={clearing} onClick={clear}>
          {clearing ? t('正在清理…') : t('清空')}
        </Button>
      </div>
    </Modal>}
  </section>;
}
