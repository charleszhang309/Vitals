import { useEffect, useState } from 'react';
import { localizedDate, t } from './i18n/messages.js';
import { nextCalendarEvent } from './CalendarWidget.jsx';
import { batteryTone, peripheralLevel } from './deckTiles.jsx';
import { number } from './format.js';

const minute = 60_000;
const clock = localizedDate({ hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const offsets = [[0, 0], [4, -3], [2, 4], [-4, 2], [-2, -4]];
const gibibyte = 1024 ** 3;
const cpuAlert = { type: 'cpu_temperature', title: 'CPU 温度告警' };
const gpuAlert = { type: 'gpu_temperature', title: 'GPU 温度告警' };
const diskAlert = { type: 'disk_space', title: '磁盘空间告警' };

function above(value, threshold) {
  return Number.isFinite(value) && value > threshold;
}

function sameRules(first, second) {
  if (first === second) return true;
  if (!first || !second || typeof first !== 'object' || typeof second !== 'object') return false;
  const keys = Object.keys(first);
  return keys.length === Object.keys(second).length &&
    keys.every((key) => Object.hasOwn(second, key) && sameRules(first[key], second[key]));
}

function advanceEpisodes(previous, samples, rules) {
  let current = sameRules(previous?.rules, rules) ? previous : { rules, epoch: -Infinity, interval: 0, hotSince: new Map() };
  for (const sample of samples) {
    const epoch = sample?.epoch ?? Date.parse(sample?.timestamp);
    if (!Number.isFinite(epoch) || epoch <= current.epoch) continue;
    const interval = sample.sampling_interval_seconds ?? 0;
    // A gap beyond the Hub's sampling tolerance breaks continuity.
    const continuous = epoch - current.epoch <= Math.max(10, Math.max(interval, current.interval) + 5) * 1000;
    const hotSince = new Map();
    const keepHot = (key) => hotSince.set(key, continuous ? current.hotSince.get(key) ?? epoch : epoch);
    if (rules.enabled.cpu_temperature) {
      for (const [id, temperature] of Object.entries(sample.cpu_temperatures ?? {})) {
        if (above(temperature, rules.cpu_temperature_c)) keepHot(`cpu:${id}`);
      }
    }
    if (rules.enabled.gpu_temperature) {
      for (const gpu of sample.gpus ?? []) {
        if (above(gpu.temperature_c, rules.gpu_temperature_c)) keepHot(`gpu:${gpu.id}`);
      }
    }
    current = { rules, epoch, interval, hotSince };
  }
  return current;
}

export function useAmbientAlerts(sample, history, rules) {
  const [episodes, setEpisodes] = useState(null);
  useEffect(() => {
    if (!rules?.enabled || sample?.active_alerts) return;
    setEpisodes((previous) => advanceEpisodes(previous, history?.length ? history : [sample], rules));
  }, [sample, history, rules]);
  if (sample?.active_alerts) return sample.active_alerts;
  if (!sample || !rules?.enabled || !sameRules(episodes?.rules, rules) ||
      episodes.epoch !== (sample.epoch ?? Date.parse(sample.timestamp))) return [];
  const cutoff = episodes.epoch - rules.temperature_seconds * 1000;
  const alerts = [];
  const sustained = (prefix) => [...episodes.hotSince].some(([key, since]) => key.startsWith(prefix) && since <= cutoff);
  if (sustained('cpu:')) alerts.push(cpuAlert);
  if (sustained('gpu:')) alerts.push(gpuAlert);
  if (rules.enabled.disk_space && sample.disks?.some((disk) => Number.isFinite(disk.free_bytes) &&
    disk.free_bytes < rules.disk_free_gib * gibibyte)) alerts.push(diskAlert);
  return alerts;
}

export function useDeckAmbient(minutes, enabled, region) {
  const [shown, setShown] = useState(false);
  useEffect(() => {
    setShown(false);
    if (!minutes || !enabled) return undefined;
    let timer;
    let active = false;
    let pointer = null;
    let swallowClick = false;
    let heldKey = null;
    function schedule() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (document.querySelector('[aria-modal="true"], dialog[open]')) { schedule(); return; }
        active = true;
        setShown(true);
        region.current?.focus({ preventScroll: true });
      }, minutes * minute);
    }
    function swallow(event) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
    function dismiss() {
      active = false;
      setShown(false);
      region.current?.focus({ preventScroll: true });
      schedule();
    }
    function pointerDown(event) {
      if (active) {
        if (pointer === null) pointer = event.pointerId;
        swallow(event);
      } else {
        swallowClick = false;
        schedule();
      }
    }
    function pointerEnd(event) {
      if (pointer === null) return;
      swallow(event);
      if (pointer !== event.pointerId) return;
      pointer = null;
      swallowClick = event.type === 'pointerup';
      dismiss();
    }
    function click(event) {
      if (!active && !swallowClick) return;
      swallow(event);
      swallowClick = false;
      if (active) dismiss();
    }
    function keyDown(event) {
      if (active || event.key === heldKey) {
        swallow(event);
        if (active) { heldKey = event.key; dismiss(); }
      } else {
        swallowClick = false;
        schedule();
      }
    }
    function keyUp(event) {
      if (event.key !== heldKey) return;
      swallow(event);
      heldKey = null;
    }
    const events = { pointerdown: pointerDown, pointerup: pointerEnd, pointercancel: pointerEnd, click, keydown: keyDown, keyup: keyUp };
    for (const [name, listener] of Object.entries(events)) window.addEventListener(name, listener, true);
    schedule();
    return () => {
      clearTimeout(timer);
      for (const [name, listener] of Object.entries(events)) window.removeEventListener(name, listener, true);
    };
  }, [minutes, enabled, region]);
  return Boolean(enabled && minutes && shown);
}

export function DeckAmbient({ track, calendar, peripherals, sample, rules, alerts = [] }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    let timer;
    function tick() {
      const instant = Date.now();
      setNow(instant);
      timer = setTimeout(tick, minute - instant % minute);
    }
    tick();
    return () => clearTimeout(timer);
  }, []);

  useEffect(() => {
    if (!navigator.wakeLock?.request) return undefined;
    let lock;
    let pending = false;
    let closed = false;
    async function acquire() {
      if (document.hidden || pending || (lock && !lock.released)) return;
      pending = true;
      try {
        lock = await navigator.wakeLock.request('screen');
        if (closed) await lock.release();
      } catch { /* wake lock is optional */ }
      finally { pending = false; }
    }
    void acquire();
    document.addEventListener('visibilitychange', acquire);
    return () => {
      closed = true;
      document.removeEventListener('visibilitychange', acquire);
      if (lock && !lock.released) void lock.release().catch(() => {});
    };
  }, []);

  const event = nextCalendarEvent(calendar, now);
  const low = (value) => Number.isFinite(value) && (rules?.peripheral_battery_percent != null
    ? value <= rules.peripheral_battery_percent : batteryTone(value) === 'hot' || batteryTone(value) === 'warm');
  const hostBattery = sample?.battery;
  const batteries = (peripherals ?? []).filter((device) => device.connected && !device.asleep && !device.charging &&
    Date.parse(device.last_seen ?? device.updated_at) >= now - 10 * minute && low(peripheralLevel(device)))
    .map((device) => ({ id: device.id, label: device.name, level: peripheralLevel(device) }));
  if (low(hostBattery?.percent) && !hostBattery.charging) {
    batteries.unshift({ id: 'host', label: t('目标主机'), level: hostBattery.percent });
  }
  const [x, y] = offsets[Math.floor(now / minute) % offsets.length];
  return <section className="deck-ambient" aria-label={t('常亮页')}>
    <div className="deck-ambient-content" style={{ transform: `translate(${x}px, ${y}px)` }}>
      <time className="deck-ambient-clock numeric" dateTime={new Date(now).toISOString()}>{clock.format(now)}</time>
      {track?.title && <p>{[track.title, track.artist].filter(Boolean).join(' · ')}</p>}
      {event && <p>{t('{p1} · {p2}', { p1: event.time, p2: event.title })}</p>}
      {batteries.slice(0, 3).map(({ id, label, level }) => <p key={id}>
        {t('{p1} 电量低 · {p2}%', { p1: label, p2: number(level, 0) })}</p>)}
      {alerts.slice(0, 3).map((alert, index) => <p key={alert.id ?? alert.type ?? index}>
        {t(alert.title || alert.message)}</p>)}
    </div>
  </section>;
}
