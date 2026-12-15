import { useId } from 'react';
import { motion } from 'framer-motion';
import { Activity, ArrowDown, ArrowUp, ArrowUpRight, Battery, Cpu, Gpu, MemoryStick } from 'lucide-react';
import { t } from './i18n/messages.js';
import { number, rate, rateText, time } from './format.js';

const modes = { get silent() { return t('静音'); }, get balanced() { return t('平衡'); }, get performance() { return t('性能'); } };
const tasks = { get idle() { return t('空闲'); }, get running() { return t('高负载运行中'); }, get completed() { return t('已完工'); } };

function gpuLoad(point) {
  const loads = point?.gpus?.map(gpu => gpu.usage_percent).filter(Number.isFinite);
  return loads?.length ? Math.max(...loads) : null;
}

const cpu = { label: 'CPU', Icon: Cpu, tone: 'blue', read: point => point?.cpu?.usage_percent };
const gpu = { label: 'GPU', Icon: Gpu, tone: 'orange', read: gpuLoad };
const memory = { get label() { return t('内存'); }, Icon: MemoryStick, tone: 'purple', read: point => point?.memory?.percent };
const battery = { get label() { return t('电池'); }, Icon: Battery, tone: 'green', read: point => point?.battery?.percent };
const clamp = value => Math.max(0, Math.min(value, 100));

// Only contiguous, timestamped samples belong on a line. Agents send snapshots.
function Trace({ history, read, value }) {
  const fillId = useId();
  if (!Number.isFinite(value)) return null;
  const points = [];
  for (let i = history.length - 1; i >= 0; i--) {
    const point = history[i];
    const { epoch } = point;
    const load = read(point);
    if (!Number.isFinite(epoch) || !Number.isFinite(load)) break;
    if (points.length) {
      const next = history[i + 1];
      const cadence = Math.max(point.sampling_interval_seconds || 0, next.sampling_interval_seconds || 0);
      if (epoch >= next.epoch || next.epoch - epoch > (cadence > 0 ? cadence * 2500 : 4500)) break;
    }
    points.push({ epoch, load });
  }
  if (points.length < 2) return <span className="host-meter" aria-hidden="true">
    <span style={{ width: clamp(value) + '%' }} />
  </span>;
  const start = points.at(-1).epoch;
  const span = points[0].epoch - start;
  const change = points[0].load - points.at(-1).load;
  const trend = change > 0 ? t('近期趋势上升') : change < 0 ? t('近期趋势下降') : t('近期趋势平稳');
  const path = points.reverse().map(({ epoch, load }) =>
    Math.round(120 * (epoch - start) / span) + ',' + (38 - clamp(load) * 0.36)).join(' ');
  return <><span className="sr-only">{trend}</span>
    <svg className="host-trace" aria-hidden="true" viewBox="0 0 120 42" preserveAspectRatio="none">
    <defs><linearGradient id={fillId} x1="0" y1="0" x2="0" y2="1">
      <stop stopColor="currentColor" stopOpacity=".3" /><stop offset="1" stopColor="currentColor" stopOpacity=".03" />
    </linearGradient></defs>
    <polygon points={'0,42 ' + path + ' 120,42'} fill={'url(#' + fillId + ')'} />
    <polyline points={path} fill="none" stroke="currentColor" strokeWidth="1.8" vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg></>;
}

function Gauge({ metric: { label, Icon, tone, read }, sample, history }) {
  const value = read(sample);
  return <span className={'host-gauge tone-' + tone}>
    <span className="host-label"><Icon size={16} aria-hidden="true" />{label}</span>
    <strong className="numeric">{number(value, 0)}{Number.isFinite(value) && <small> %</small>}</strong>
    <Trace history={history} read={read} value={value} />
  </span>;
}

export default function HostSummary({ telemetry, hub, device, waiting, onOpen }) {
  const sample = waiting ? null : device ? device.snapshot : telemetry?.sample;
  const history = device || waiting ? [] : telemetry?.history ?? [];
  const mac = (device?.os ?? hub.platform) === 'macos';
  const metrics = mac || device ? (sample?.battery ? [cpu, battery, memory] : [cpu, memory]) : [cpu, gpu, memory];
  const online = !waiting && (device ? device.online && !device.statusUnknown : telemetry?.connection === 'online');
  const canOpen = !waiting && (!device || online);
  const status = waiting ? t('正在读取设备…') : device?.statusUnknown ? t('状态未知')
    : online ? t('在线') : device ? t('已休眠或离线') : telemetry?.connection === 'offline' ? t('连接中断') : t('连接中');
  const mode = sample?.power?.mode;
  const task = sample?.task?.state;
  const taskLabel = Object.hasOwn(tasks, task) ? tasks[task] : null;
  const alerts = sample?.last_alerts?.length ?? 0;
  const download = rate(sample?.network?.download_bytes_per_sec);
  const name = device?.name ?? hub.name;
  const last = sample?.timestamp ?? sample?.epoch ?? device?.last_seen;
  return <motion.button type="button" whileTap={canOpen ? { scale: 0.985 } : undefined} className="surface host-dashboard"
    disabled={!canOpen} onClick={onOpen} aria-haspopup={canOpen ? 'dialog' : undefined}>
    <span className="host-identity">
      <span className="metric-icon tone-blue"><Activity size={19} aria-hidden="true" /></span>
      {!waiting && <strong title={name}>{name}</strong>}
      <span className="host-status"><span className={'state-dot' + (online ? ' live-dot' : '')} />{status}</span>
      {canOpen && <span className="host-link">{t('硬件监控')}<ArrowUpRight size={16} aria-hidden="true" /></span>}
    </span>
    <span className="host-readings" style={{ '--columns': metrics.length + 1 }}>
      {metrics.map(metric => <Gauge key={metric.label} metric={metric} sample={sample} history={history} />)}
      <span className="host-traffic tone-blue">
        <span className="host-label"><ArrowDown size={16} aria-hidden="true" />{t('下载')}</span>
        <strong className="numeric">{download.value}{download.unit && <small> {download.unit}</small>}</strong>
        <span className="host-upload numeric"><ArrowUp size={13} aria-hidden="true" />{t('上传')} {rateText(sample?.network?.upload_bytes_per_sec)}</span>
      </span>
    </span>
    {sample && <span className="host-notes">
      {!device && !mac && mode && <span>{t('电源模式')} <b>{Object.hasOwn(modes, mode) ? modes[mode] : mode}</b></span>}
      {!device && taskLabel && <span>{t('任务与告警')} <b>{taskLabel}</b></span>}
      {alerts > 0 && <b className="host-warning">{t('{p1} 项告警', { p1: alerts })}</b>}
      {last && <span className="numeric">{online ? t('最近更新') : t('最后收到')} {time(last, !online)}</span>}
    </span>}
  </motion.button>;
}
