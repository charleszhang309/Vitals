import { BatteryCharging, Gamepad2, Headphones, Keyboard, Mouse, Usb } from 'lucide-react';
import { t } from './i18n/messages.js';
import { batteryTone, partsText, peripheralLevel } from './deckTiles.jsx';
import { usePeripherals } from './deckApps.jsx';
import { reports } from './controlDevice.js';
import { number, peripheralSleepLabel } from './format.js';

const kindIcons = { mouse: Mouse, keyboard: Keyboard, headset: Headphones, earbuds: Headphones, controller: Gamepad2 };
const kindNames = { mouse: '鼠标', keyboard: '键盘', headset: '耳机', earbuds: '耳机', controller: '手柄', other: '外设' };

/** Lowest battery first; devices without a reading go last. */
export function sortPeripherals(devices) {
  return [...(devices ?? [])].sort((a, b) => (peripheralLevel(a) ?? 101) - (peripheralLevel(b) ?? 101));
}

function PeripheralRow({ device, compact }) {
  const Icon = kindIcons[device.kind] ?? Usb;
  const level = peripheralLevel(device);
  const tone = device.asleep ? null : batteryTone(level);
  const parts = device.parts ? partsText(device) : '';
  return <li className="peripheral-row" data-tone={tone ?? undefined} data-asleep={device.asleep || undefined}>
    <span className="peripheral-icon" aria-hidden="true"><Icon size={compact ? 16 : 18} /></span>
    <span className="peripheral-text">
      <strong title={device.name}>{device.name}</strong>
      {!compact && !device.asleep && <small>{parts || t(kindNames[device.kind] ?? '外设')}</small>}
    </span>
    <span className="peripheral-level numeric">
      {!device.asleep && device.charging && <BatteryCharging size={14} aria-label={t('充电中')} />}
      {level == null ? '—' : t('{p1}%', { p1: number(level, 0) })}
    </span>
    {device.asleep ? <small className="peripheral-sleep muted">{peripheralSleepLabel(device.updated_at)}</small>
      : <span className="peripheral-bar" aria-hidden="true"><span style={{ width: `${level ?? 0}%` }} /></span>}
  </li>;
}

export function PeripheralList({ devices, limit, compact = false }) {
  const shown = sortPeripherals(devices).slice(0, limit ?? undefined);
  return <ul className="peripheral-list" data-compact={compact || undefined} aria-label={t('外设电量')}>
    {shown.map((device) => <PeripheralRow key={device.id} device={device} compact={compact} />)}
  </ul>;
}

/** Control page panel for the selected host. Hidden when the host doesn't report peripherals. */
export function PeripheralsPanel({ target }) {
  const capable = reports(target, 'peripherals');
  const { devices } = usePeripherals(target?.device_id, capable);
  if (!capable) return null;
  return <section className="surface panel peripherals-panel" aria-labelledby="peripherals-heading">
    <div className="panel-header"><h2 id="peripherals-heading">{t('外设电量')}</h2></div>
    {devices === null ? <p className="muted subtle-line" role="status">{t('正在读取外设…')}</p>
      : devices.length ? <PeripheralList devices={devices} />
      : <p className="muted subtle-line">{t('没有连接可读取电量的外设')}</p>}
  </section>;
}

/** Overview Bento card: two lowest on a 1×1 card, up to four when wide. */
export function PeripheralsPreview({ target, wide }) {
  const { devices } = usePeripherals(target?.device_id, true);
  if (devices === null) return <p className="muted" role="status">{t('正在读取外设…')}</p>;
  if (!devices.length) return <p className="muted">{t('没有连接可读取电量的外设')}</p>;
  return <PeripheralList devices={devices} limit={wide ? 4 : 2} compact={!wide} />;
}

export function PeripheralsDetails({ target }) {
  const { devices } = usePeripherals(target?.device_id, true);
  if (devices === null) return <p className="muted" role="status">{t('正在读取外设…')}</p>;
  return devices.length ? <PeripheralList devices={devices} /> : <p className="muted">{t('没有连接可读取电量的外设')}</p>;
}
