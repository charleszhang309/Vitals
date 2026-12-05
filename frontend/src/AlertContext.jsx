import { useState } from 'react';
import useResource from './useOverviewResource.js';
import { localizedDate, t } from './i18n/messages.js';
import { Modal } from './ui.jsx';

const sampleTime = localizedDate({ hour: '2-digit', minute: '2-digit', second: '2-digit' });
const clock = localizedDate({ hour: '2-digit', minute: '2-digit' });

export function timelineSegments(data, history) {
  const start = Date.parse(data.start), end = Date.parse(data.end);
  const readings = new Map(data.points.map((p) => [Date.parse(p.at), p]));
  const targets = data.targets ?? [data.target];
  // Older hubs cannot establish that a restored alert belongs to this hub.
  for (const sample of data.device === 'hub' && data.live_allowed === true ? history : []) {
    if (data.metric === 'peripheral_battery') {
      for (const device of sample.peripherals ?? []) {
        const at = Date.parse(device.updated_at);
        if (targets.includes(device.id) && Number.isFinite(device.battery) && at >= start && at <= end && !readings.has(at)) {
          readings.set(at, { value: device.battery, interval: 60 });
        }
      }
      continue;
    }
    const at = Date.parse(sample.timestamp);
    if (!(at >= start && at <= end)) continue;
    let values = [];
    if (data.metric === 'cpu_temperature') values = targets.map((id) => sample.cpu_temperatures?.[id]);
    if (data.metric === 'gpu_temperature') values = sample.gpus?.filter((g) => targets.includes(g.id)).map((g) => g.temperature_c) ?? [];
    if (data.metric === 'disk_space') values = sample.disks?.filter((d) => targets.includes(d.mountpoint)).map((d) => Number.isFinite(d.free_bytes) ? d.free_bytes / 2 ** 30 : null) ?? [];
    values = values.filter(Number.isFinite);
    if (values.length) readings.set(at, { value: (data.unit === '°C' ? Math.max : Math.min)(...values), interval: sample.sampling_interval_seconds });
  }
  const groups = [];
  let previous;
  for (const [at, point] of [...readings].sort(([a], [b]) => a - b)) {
    const continuous = previous && (previous.segment != null && point.segment != null
      ? previous.segment === point.segment : at - previous.at <= 2000 * (point.interval || 0));
    if (!continuous) groups.push([]);
    groups.at(-1).push({ ...point, at });
    previous = { ...point, at };
  }
  return groups;
}

export default function AlertContext({ item, history, onClose }) {
  const { data, error } = useResource('/api/alerts/' + item.id + '/context', null);
  const [showReadings, setShowReadings] = useState(false);
  const [recent] = useState(() => history);
  const groups = data ? timelineSegments(data, recent) : [];
  const points = groups.flat();
  let chart;
  if (points.length) {
    const start = Date.parse(data.start), end = Date.parse(data.end);
    const values = points.map((p) => p.value);
    if (data.threshold != null) values.push(data.threshold);
    const high = Math.max(...values);
    const low = Math.min(...values);
    const x = (at) => 7 + 306 * (at - start) / (end - start);
    const y = (value) => high === low ? 52 : 94 - 84 * (value - low) / (high - low);
    const missing = groups.length > 1 || points[0].at - start > 2000 * (points[0].interval ?? 0)
      || end - points.at(-1).at > 2000 * (points.at(-1).interval ?? 0);
    chart = <figure className="alert-context">
      <svg viewBox="0 0 320 104" role="img" aria-label={t(item.title)}>
        {data.threshold != null && <path d={`M7 ${y(data.threshold)} H313`} stroke="var(--orange)" strokeDasharray="4 3" />}
        <path d={`M${x(Date.parse(data.alert_at))} 3 V101`} stroke="var(--muted)" strokeDasharray="2 2" />
        {groups.map((group) => <g key={group[0].at} fill="var(--blue)">
          <polyline fill="none" stroke="var(--blue)" points={group.map((p) => x(p.at) + ',' + y(p.value)).join(' ')} />
          {group.map((p) => <circle key={p.at} cx={x(p.at)} cy={y(p.value)} r="2"><title>{clock.format(p.at)} · {p.value} {data.unit}</title></circle>)}
        </g>)}
      </svg>
      <figcaption><div className="settings-row numeric"><time>{clock.format(start)}</time><time>{clock.format(end)}</time></div>
        {t('告警时间')} {clock.format(Date.parse(data.alert_at))} · {t('告警阈值')} {data.threshold == null ? '—' : `${data.threshold} ${data.unit}`}
        {data.current_threshold != null && <> · {t('当前阈值')} {data.current_threshold} {data.unit}</>}
        {missing && <p className="muted">{t('部分时段无数据')}</p>}
      </figcaption>
      <details onToggle={event => setShowReadings(event.currentTarget.open)}><summary>{t('采样记录')}</summary>
        {showReadings && <table><caption>{t('采样记录')}</caption><thead><tr><th>{t('采样时间')}</th><th>{t('测量值')}</th></tr></thead>
          {groups.map((group, index) => <tbody key={group[0].at}>
            {(index > 0 || group[0].at - start > 2000 * (group[0].interval ?? 0)) &&
              <tr><td>{sampleTime.format(index ? groups[index - 1].at(-1).at : start)} – {sampleTime.format(group[0].at)}</td><td>{t('部分时段无数据')}</td></tr>}
            {group.map(point => <tr key={point.at}><td>{sampleTime.format(point.at)}</td><td>{point.value} {data.unit}</td></tr>)}
          </tbody>)}
          {end - points.at(-1).at > 2000 * (points.at(-1).interval ?? 0) &&
            <tbody><tr><td>{sampleTime.format(points.at(-1).at)} – {sampleTime.format(end)}</td><td>{t('部分时段无数据')}</td></tr></tbody>}
        </table>}
      </details></figure>;
  }
  return <Modal id="alert-context" title={t('查看前后')} onClose={onClose}>
    <strong>{t(item.title)} · {item.target}</strong>
    {error ? <p className="feedback error" role="alert">{error}</p> : chart ?? <p className="section-empty">{t(data ? '没有该时段的记录' : '正在读取…')}</p>}
  </Modal>;
}
