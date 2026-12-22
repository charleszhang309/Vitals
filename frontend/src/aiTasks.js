import { useEffect, useState, useSyncExternalStore } from 'react';
import { request } from './api.js';
import { localizedNumber, t } from './i18n/messages.js';

export const taskStates = ['needs_user', 'running', 'error', 'completed'];
const stateKeys = { needs_user: '需要你', running: '运行中', error: '异常', completed: '完成' };
const detailKeys = {
  question: '等待回答', approval: '等待批准', quiet: '可能在等待',
  interrupted: '已中断', failed: '失败', stale: '可能已中断',
};
const toolKeys = { codex: 'Codex', claude_code: 'Claude Code' };
const clientKeys = { vitals: 'Vitals', desktop: '桌面端', cli: '命令行', exec: '非交互模式', ide: 'IDE', unknown: '未知客户端' };
const count = localizedNumber({ maximumFractionDigits: 0 });

export const aiTaskStateLabel = (state) => t(stateKeys[state]);
export const aiTaskDetailLabel = (detail) => detail ? t(detailKeys[detail]) : '';
export const aiTaskToolLabel = (tool) => t(toolKeys[tool]);
export const aiTaskClientLabel = (client) => t(clientKeys[client]);
export const aiTaskTitle = (task) => task.title || task.project || t('未命名 AI 任务');
export const aiTaskDeviceId = (deviceId) => deviceId === 'hub' ? 'host' : deviceId;

export function groupAiTasks(tasks) {
  const groups = Object.fromEntries(taskStates.map((state) => [state, []]));
  for (const task of tasks) if (Object.hasOwn(groups, task.state)) groups[task.state].push(task);
  for (const state of taskStates) {
    groups[state].sort((a, b) => b.last_activity_at - a.last_activity_at || a.id.localeCompare(b.id));
  }
  return groups;
}

export function isActiveAiTask({ state }) {
  return state === 'running' || state === 'needs_user';
}

function elapsedSeconds(task, now) {
  if (!Number.isFinite(task.turn_started_at)) return null;
  const end = isActiveAiTask(task) ? now : (task.ended_at ?? task.last_activity_at);
  return Math.max(0, Math.floor((end - task.turn_started_at) / 1000));
}

export function formatAiTaskClock(task, now) {
  const seconds = elapsedSeconds(task, now);
  if (seconds === null) return '';
  const hours = Math.floor(seconds / 3600);
  const minutes = String(Math.floor(seconds / 60) % 60).padStart(2, '0');
  const remainder = String(seconds % 60).padStart(2, '0');
  return hours ? `${hours}:${minutes}:${remainder}` : `${minutes}:${remainder}`;
}

export function formatAiTaskElapsed(task, now) {
  const seconds = elapsedSeconds(task, now);
  if (seconds === null) return '';
  if (seconds < 60) return t('{p1} 秒', { p1: count.format(seconds) });
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return t('{p1} 分钟', { p1: count.format(minutes) });
  return t('{p1} 小时 {p2} 分', { p1: count.format(Math.floor(minutes / 60)), p2: count.format(minutes % 60) });
}

export function formatAiTaskActivity(timestamp, now) {
  const seconds = Math.max(0, Math.floor((now - timestamp) / 1000));
  return seconds === 0 ? t('刚刚有活动') : seconds < 60
    ? t('{p1} 秒前有活动', { p1: count.format(seconds) })
    : t('{p1}有活动', { p1: formatAiTaskAge(timestamp, now) });
}

export function aiTaskTimelinePosition(task, now, retentionHours) {
  const start = now - retentionHours * 3_600_000;
  const end = isActiveAiTask(task) ? now : (task.ended_at ?? task.last_activity_at);
  if (!Number.isFinite(task.turn_started_at) || task.turn_started_at > now || end < start || end < task.turn_started_at) return null;
  const percent = (time) => 100 * (Math.min(now, Math.max(start, time)) - start) / (now - start);
  const left = percent(task.turn_started_at);
  return { left, width: percent(end) - left };
}

const MAX_TIMELINE_TRACKS = 4;

export function aiTaskTimelineTracks(tasks, now, retentionHours) {
  const tracks = [[]];
  const ends = [-Infinity];
  for (const task of [...tasks].sort((a, b) => a.turn_started_at - b.turn_started_at)) {
    const position = aiTaskTimelinePosition(task, now, retentionHours);
    if (!position) continue;
    let index = ends.findIndex(end => end <= task.turn_started_at);
    if (index === -1 && tracks.length < MAX_TIMELINE_TRACKS) {
      index = tracks.length;
      tracks.push([]);
      ends.push(-Infinity);
    }
    const overflow = index === -1;
    if (overflow) index = MAX_TIMELINE_TRACKS - 1;
    const end = isActiveAiTask(task) ? now : (task.ended_at ?? task.last_activity_at);
    ends[index] = Math.max(ends[index], end);
    tracks[index].push({ task, position, overflow });
  }
  return tracks;
}

export function formatAiTaskAge(timestamp, now) {
  const minutes = Math.max(0, Math.floor((now - timestamp) / 60_000));
  if (minutes === 0) return t('刚刚');
  if (minutes < 60) return t('{p1} 分钟前', { p1: count.format(minutes) });
  return t('{p1} 小时前', { p1: count.format(Math.floor(minutes / 60)) });
}

const listeners = new Set();
let resource = { data: null, failed: false };
let needsSnapshot = true;
let pending;
let readers = 0;
let reconnectReaders = 0;

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

const getResource = () => resource;
export const visibleAiTasks = data => data?.enabled ? data.tasks : data?.tasks.filter(task => task.managed) ?? [];
export const codexEnabled = data => data?.codex_tasks_enabled === true;
const isEnabled = () => resource.data?.enabled === true || codexEnabled(resource.data);

// Current frames always include the flag. Bridge a local save only for older hubs.
let savedCodexEnabled;
function withCodexSetting(data) {
  if (data.codex_tasks_enabled != null) savedCodexEnabled = undefined;
  if (savedCodexEnabled == null || data.tasks.some(task => task.managed)) return data;
  return { ...data, codex_tasks_enabled: savedCodexEnabled };
}

export function codexSettingsSaved(enabled, refresh = false) {
  if (!refresh && resource.data?.codex_tasks_enabled === enabled) return;
  savedCodexEnabled = enabled;
  const data = resource.data ?? { enabled: false, tasks: [], devices: [] };
  publish({ ...resource, data: { ...data, codex_tasks_enabled: enabled } });
}

// Layout only needs the flag from live pushes or the existing cache, never a GET.
export function useAiTasksEnabled() {
  return useSyncExternalStore(subscribe, isEnabled);
}

function publish(next) {
  resource = next;
  for (const listener of listeners) listener();
}

export function receiveAiTasks(data) {
  needsSnapshot = false;
  pending?.abort();
  pending = undefined;
  publish({ data: withCodexSetting(data), failed: false });
}

export function reconcileMissingAiTasks() {
  // Collection may have stopped while disconnected, with no reader to refresh the cache.
  if (isEnabled()) receiveAiTasks({ enabled: false, codex_tasks_enabled: false, tasks: [], devices: [] });
}

async function loadSnapshot() {
  const controller = new AbortController();
  pending = controller;
  try {
    const data = await request('/api/ai-tasks', { signal: controller.signal });
    if (!controller.signal.aborted) {
      needsSnapshot = false;
      publish({ data: withCodexSetting(data), failed: false });
    }
  } catch {
    if (!controller.signal.aborted && !resource.data) publish({ data: null, failed: true });
  } finally {
    if (pending === controller) pending = undefined;
  }
}

export function refreshAiTasksOnReconnect() {
  needsSnapshot = true;
  pending?.abort();
  pending = undefined;
  if (reconnectReaders) void loadSnapshot();
}

export function useAiTasks(read = true, refreshOnReconnect = false) {
  const snapshot = useSyncExternalStore(subscribe, getResource);
  useEffect(() => {
    if (!read) return;
    readers += 1;
    if (refreshOnReconnect) reconnectReaders += 1;
    if (!pending && needsSnapshot) void loadSnapshot();
    return () => {
      readers -= 1;
      if (refreshOnReconnect) reconnectReaders -= 1;
      // Let an immediate remount reuse the request, including Strict Mode's effect replay.
      queueMicrotask(() => {
        if (readers || !pending) return;
        pending.abort();
        pending = undefined;
      });
    };
  }, [read, refreshOnReconnect]);
  return snapshot;
}

// Device-local and bounded. A new turn can finish under the same task ID.
const viewed = new Set();
const completionKey = (id, task) => JSON.stringify([id, task.ended_at ?? task.last_activity_at]);
export const viewedCompletion = task => viewed.has(completionKey(task.id, task));

export function useViewedCompletion(task, id, row) {
  const key = id && task.state === 'completed' ? completionKey(id, task) : null;
  useEffect(() => {
    if (!key || viewed.has(key)) return;
    let visible = !row || typeof IntersectionObserver !== 'function';
    let observer, disposed = false;
    function cleanup() {
      disposed = true;
      observer?.disconnect();
      document.removeEventListener('visibilitychange', acknowledge);
    }
    function acknowledge() {
      if (disposed || !visible || document.hidden) return;
      viewed.add(key);
      if (viewed.size > 512) viewed.delete(viewed.values().next().value);
      cleanup();
      // A mounted Deck key must update even if no more telemetry arrives.
      publish({ ...resource });
    }
    document.addEventListener('visibilitychange', acknowledge);
    if (!visible) {
      observer = new IntersectionObserver(entries => {
        visible = entries.at(-1).isIntersecting;
        acknowledge();
      });
      observer.observe(row.current);
    } else acknowledge();
    return cleanup;
  }, [key, row]);
}

export function useVisibleAiTaskClock(ref, active, interval = 1_000) {
  const [, setTick] = useState(0);
  useEffect(() => {
    const target = ref.current;
    if (!active || !target || typeof IntersectionObserver !== 'function') return;
    let visible = false;
    let timer;
    let disposed = false;
    let lastTick = Date.now();
    function tick() {
      const now = Date.now();
      if (visible && !document.hidden && now - lastTick >= interval) {
        lastTick = now;
        setTick(now);
      }
    }
    function sync() {
      if (disposed) return;
      if (visible && !document.hidden) {
        tick();
        timer ??= window.setInterval(tick, interval);
      } else {
        window.clearInterval(timer);
        timer = undefined;
      }
    }
    const observer = new IntersectionObserver(([entry]) => {
      visible = entry.isIntersecting;
      sync();
    });
    observer.observe(target);
    document.addEventListener('visibilitychange', sync);
    return () => {
      disposed = true;
      observer.disconnect();
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', sync);
    };
  }, [ref, active, interval]);
  return Date.now();
}
