import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import {
  ArrowLeft, Check, ChevronLeft, ChevronRight, FolderOpen,
  Grip, Layers, Maximize2, Minimize2, Pause, Pencil, Plug, X,
} from 'lucide-react';
import { AnimatePresence } from 'framer-motion';
import { DeckPreview } from './DeckPreview.jsx';
import { readDeckJson, stringifyDeck } from './deckJson.js';
import { CUSTOM_ICON_RE } from './deckIcons.js';
import { Button, IconButton, Modal } from './ui.jsx';
import { httpUrl, request, sendJson } from './api.js';
import useResource from './useOverviewResource.js';
import { useMedia } from './useMedia.js';
import { getLocale, t } from './i18n/messages.js';
import { freshTile, SceneEditor, TileEditor } from './DeckEditor.jsx';
import { DeckTaskSheets } from './DeckAiTasks.jsx';
import { KeyIcon, labelFor, LiveReadout, tileState } from './deckTiles.jsx';
import { APP_ICON_RE, useApps } from './deckApps.jsx';
import DeckProfiles from './DeckProfiles.jsx';
import { deckActionTile, deckSlots, fitsDeckGrid, grids } from './deckLayout.js';
import { deckTarget, HUB_DEVICE_ID, KEYBOARD_ACTIONS, keyboardBlockReason, reports, targetState, usesKeyboard } from './controlDevice.js';
import DeckPlugins from './DeckPlugins.jsx';
import { pauseKey, useDeckDisplaySwitch, zenKey } from './useDeckDisplaySwitch.js';
import { TouchStrip as DeckTouchStrip, useDeckAudioGuard, useDeckFaders, usesCachedAudio } from './DeckTouchStrip.jsx';
import ScreenshotControl from './ScreenshotControl.jsx';
import { desktopPlatform } from './DesktopChrome.jsx';
import './deck.css';
import { autoScene, fromTemplate } from './deckTemplates.js';
import useDeckScene from './useDeckScene.js';
import { DeckAmbient, useDeckAmbient } from './DeckAmbient.jsx';

const root = '/api/deck';
const layoutLimit = 256 * 1024;
const recordingPermission = '请给 Vitals 授予录屏权限，然后重启 Vitals。';
const canceledAction = '目标或布局已更改，操作已取消。请重新选择按键。';
const keyboardMessages = {
  disabled: '这台 Mac 未开启 Deck 键盘控制，请在这台 Mac 的 Vitals 中开启',
  permission: 'Mac 尚未允许 Vitals 发送按键，请在这台 Mac 的 Vitals 中授予键盘控制权限后重试',
};
const keyboardNotices = {
  disabled: '{p1} 未开启 Deck 键盘控制，快捷键类按键暂不可用。',
  permission: '{p1} 尚未授予键盘控制权限，快捷键类按键暂不可用。',
};
const restoreLabels = {
  percent: '音量', muted: '静音', input_percent: '麦克风音量', input_muted: '麦克风静音',
  power: '电源模式', media: '媒体控制',
};
const enterDetails = { timeout: '执行超时', unknown: '未收到设备确认', stale: '场景已更改', expired: '动作已过期',
  readback_mismatch: '设备状态与请求的设置不一致', unconfirmed: '已发送播放控制，但播放器未确认' };

function selectedScene(layout, id) {
  return layout?.scenes.find((item) => item.id === id) ?? layout?.scenes.find((item) => !item.folder);
}

function layoutJson(layout) {
  const json = stringifyDeck(layout);
  if (new Blob([json]).size > layoutLimit) throw new Error(t('Deck 布局超过大小限制'));
  return json;
}

function stepBlockReason({ id, params }, { focus, blockReason, screenRecording, audio, relativeAudio }) {
  if (id === 'focus' && !focus?.available) return '未同步';
  if (KEYBOARD_ACTIONS.has(id)) return keyboardMessages[blockReason];
  if (id === 'screenshot' && screenRecording === false) return recordingPermission;
  if ((id === 'mute' || id === 'volume') && !relativeAudio) return '请更新 Mac Agent 以使用 Deck 相对音量和静音控制。';
  if (!['mute', 'volume', 'audio_cycle', 'audio_device'].includes(id)) return null;
  const input = params?.direction === 'input';
  const devices = audio?.[input ? 'input_devices' : 'devices'];
  if (id === 'audio_cycle') return devices?.length >= 2 ? null : '音频设备暂不可用';
  if (id === 'audio_device') return devices?.some(device => device.id === params.device_id) ? null : '音频设备暂不可用';
  const field = id === 'mute' ? 'muted' : 'percent';
  return audio?.[input ? 'input_' + field : field] == null || (!input && audio.available === false) ? '音频设备暂不可用' : null;
}

function tileBlockReason(tile, context) {
  if (tile?.live === 'focus' && !context.focus?.available) return '未同步';
  // The local freshness deadline gates execution while the hub preview stays valid.
  if (context.audioUpdating && usesCachedAudio(tile)) return '更新中';
  for (const step of tile?.steps ?? []) {
    const reason = stepBlockReason(step.action, context);
    if (reason) return reason;
  }
  return null;
}

const profileUrl = (device) => `${root}?device=${encodeURIComponent(device)}`;
const revisionReset = (previous, next) => previous >= Number.MAX_SAFE_INTEGER - 1 && next >= 0 && next < previous;
const fileSlug = (name) => String(name).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'device';

/** Scene switcher with a container-local sliding highlight (same technique as Segmented). */
function SceneRail({ list, scene, trail, onSelect }) {
  const railRef = useRef(null);
  const highlightRef = useRef(null);
  const measured = useRef(false);
  const sceneKey = list.map(({ id, title }) => `${id}:${title}`).join('|');
  useLayoutEffect(() => {
    const rail = railRef.current;
    const highlight = highlightRef.current;
    if (!rail || !highlight) return undefined;
    function sync(animate) {
      const active = rail.querySelector('[aria-pressed="true"]');
      if (!active) { highlight.style.opacity = '0'; return; }
      highlight.dataset.animated = animate ? 'true' : 'false';
      highlight.style.opacity = '1';
      highlight.style.width = `${active.offsetWidth}px`;
      highlight.style.height = `${active.offsetHeight}px`;
      highlight.style.transform = `translate3d(${active.offsetLeft}px, ${active.offsetTop}px, 0)`;
    }
    sync(measured.current);
    measured.current = true;
    if (typeof ResizeObserver === 'undefined') return undefined;
    let frame;
    const observer = new ResizeObserver(() => {
      if (frame !== undefined) return;
      frame = requestAnimationFrame(() => {
        frame = undefined;
        sync(false);
      });
    });
    observer.observe(rail);
    return () => {
      observer.disconnect();
      if (frame !== undefined) cancelAnimationFrame(frame);
    };
  }, [scene?.id, sceneKey, trail.length]);
  return <div className="deck-scene-list" ref={railRef} aria-label={t('场景')}>
    {!trail.length && <span className="deck-scene-highlight" ref={highlightRef} aria-hidden="true" />}
    {trail.length ? <strong className="deck-folder-crumb"><FolderOpen size={13} aria-hidden="true" />{t(scene.title)}</strong> : list.map((item) =>
      <button type="button" key={item.id} className="deck-scene-pill" aria-pressed={item.id === scene.id} onClick={() => onSelect(item.id)}>
        {item.folder && <FolderOpen size={13} aria-hidden="true" />}
        {item.icon && <span className="deck-scene-icon" data-deck-color={item.color} aria-hidden="true">{item.icon}</span>}{t(item.title)}
      </button>)}
  </div>;
}

export default function DeckPage({ close, hub, hubOffline, devices, defaultDevice, sample, focus, refreshDevices, onTarget, calendar, ambientMinutes, onAmbientMinutes }) {
  const [selection, setSelection] = useState(defaultDevice);
  const target = deckTarget(selection, hub, devices);
  // Tell the shell which host the Deck is driving so that agent keeps full-rate sampling.
  useEffect(() => { onTarget?.(target.device_id); }, [onTarget, target.device_id]);
  const [saved, setSaved] = useState(null);
  // Services from v3.2 return `device` and keep one layout per target host.
  const profilesSupported = typeof saved?.device === 'string';
  const layoutReady = !profilesSupported || saved.device === target.device_id;
  const targetReady = !target.statusUnknown && layoutReady;
  const blockReason = keyboardBlockReason(target);
  const keysBlocked = blockReason !== null;
  const [announcedRevision, setAnnouncedRevision] = useState(-1);
  const [draft, setDraft] = useState(null);
  const [entry, setEntry] = useState(null);
  const [sceneId, setScene] = useState(null);
  const [foregroundEvent, setForegroundEvent] = useState(null);
  const [chip, setChip] = useState('');
  const tracked = useRef(null);
  const manualFor = useRef(null);
  const [folderTrail, setTrail] = useState([]);
  const [moveFrom, setMoveFrom] = useState(null);
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState(null);
  const hold = useRef(null);
  const suppressTap = useRef(null);
  const [confirm, setConfirm] = useState(null);
  const [tasksOpen, setTasksOpen] = useState(false);
  const [pluginsOpen, setPluginsOpen] = useState(false);
  const [message, setMessage] = useState(null);
  const [sceneNotice, setSceneNotice] = useState('');
  const [syncConflict, setSyncConflict] = useState(false);
  const [zen, saveZen] = useDeckDisplaySwitch(zenKey);
  const [zenIdle, setZenIdle] = useState(false);
  const [profilesOpen, setProfilesOpen] = useState(false);
  const [feedback, setFeedback] = useState({});
  const fileInput = useRef(null);
  const region = useRef(null);
  const screenshot = useRef(null);
  const drag = useRef(null);
  const swipe = useRef(null);
  const skipSwipeClick = useRef(0);
  const skipDragClick = useRef(false);
  const sending = useRef(null);
  const alive = useRef(true);
  const revision = useRef(-1);
  const draftRef = useRef(null);
  const profileRef = useRef(target.device_id);
  const savedDevice = useRef(null);
  const loader = useRef(null);
  const confirmationId = useId();
  const layout = draft ?? saved?.layout;
  const savedRevision = saved?.revision;
  const editing = Boolean(draft);
  const audioTarget = target.device_id;
  const audioUpdating = useDeckAudioGuard(audioTarget, target);
  const { activeScene, generation: sceneGeneration, ready: sceneReady, failed: sceneFailed, activate, reconnect } = useDeckScene(
    audioTarget, layoutReady ? savedRevision : undefined,
    targetReady && !editing && savedRevision != null && savedRevision >= announcedRevision,
    completeScene, reportError, resetScene, saved?.layout.scenes);
  const canRun = targetReady && sceneReady && savedRevision >= announcedRevision;
  const scene = (editing || sceneReady) ? selectedScene(layout, sceneId ?? activeScene) : undefined;
  const appIcons = useApps(audioTarget, canRun && Boolean(scene?.tiles.some((tile) => APP_ICON_RE.test(tile?.icon ?? ''))));
  const list = layout?.scenes.filter((item) => draft || !item.folder) ?? [];
  const initialParent = !sceneId && !draft && scene?.folder
    ? list.find((item) => item.tiles.some((tile) => tile?.page === scene.id)) ?? list[0] : null;
  const trail = initialParent && !folderTrail.length ? [initialParent.id] : folderTrail;
  const [columns, rows] = grids[scene?.grid] ?? [3, 2];
  const { data: catalog, retry: refreshCatalog } = useResource(`${root}/catalog`, 60_000);
  const { data: hostAudio, setData: setHostAudio, retry: refreshAudio } = useResource(`${root}/audio?target=hub`, 2500, target.device_id === HUB_DEVICE_ID);
  const foreground = foregroundEvent?.device === audioTarget ? foregroundEvent.foreground_app : target.foreground_app;
  const [paused, savePaused] = useDeckDisplaySwitch(pauseKey(audioTarget));
  function togglePause() {
    savePaused(!paused, true);
  }
  const currentTarget = useRef(audioTarget);
  currentTarget.current = canRun ? audioTarget : null;
  const localTarget = audioTarget === HUB_DEVICE_ID;
  const profileDevice = profilesSupported ? audioTarget : null;
  const media = useMedia(localTarget);
  const targetTrack = localTarget ? media.current : target.snapshot?.media && { ...target.snapshot.media, agent_id: audioTarget };
  function reportError(text) { setMessage({ text, error: true }); }
  const faders = useDeckFaders(canRun ? audioTarget : null, localTarget ? hostAudio : target.snapshot?.volume, setHostAudio, refreshDevices, reportError);
  const audio = audioUpdating ? null : faders.values;
  const eligibility = { focus, blockReason, audio: target.snapshot?.audio_refresh_pending ? null : faders.values, audioUpdating,
    relativeAudio: localTarget || target.snapshot?.capabilities?.includes('scene_control_v2'),
    screenRecording: (target.snapshot?.permissions ?? target.permissions)?.screen_recording };
  const execution = useRef(null);
  useLayoutEffect(() => {
    execution.current = { eligibility, scene, announcedRevision };
  });
  const { data: ai } = useResource('/api/ai/usage', 60_000, Boolean(scene?.tiles.some((tile) => tile?.live === 'ai')));
  const system = targetState(target);
  const activeSceneId = scene?.id;
  const previewTile = targetReady && deckActionTile(preview, audioTarget, Math.max(savedRevision ?? -1, announcedRevision), scene);
  const feedbackKey = scene?.tiles.flatMap((tile, index) => tile?.feedback ? [index] : []).join(',');
  const ambient = useDeckAmbient(ambientMinutes, Boolean(scene) && !tasksOpen && !editing && !profilesOpen && !pluginsOpen && !preview && !confirm && !busy, region);
  const hubBatteries = localTarget && reports(target, 'peripherals');
  const pollsPeripherals = hubBatteries && scene?.tiles.some((tile) => tile?.live === 'peripherals');
  const { data: hubPeripherals } = useResource(ambient ? '/api/alerts/ambient' : '/api/peripherals?target=hub', !ambient && pollsPeripherals ? 60_000 : null,
    Boolean(pollsPeripherals || (hubBatteries && ambient)));
  const peripherals = localTarget ? sample?.peripherals ?? hubPeripherals?.devices : target.snapshot?.peripherals;
  const ambientPeripherals = localTarget ? hubPeripherals?.devices ?? peripherals : peripherals;
  const ambientSample = localTarget ? sample : target.snapshot;
  const lowBatteries = localTarget ? hubPeripherals?.low : ambientSample?.low_batteries;
  const savedTile = (action) => deckActionTile(action, audioTarget, Math.max(savedRevision ?? -1, announcedRevision),
    saved?.layout.scenes.find((s) => s.id === scene?.id));
  const matchesSaved = (action) => Boolean(savedTile(action)) && JSON.stringify(savedTile(action).steps) === JSON.stringify(scene?.tiles[action.slot]?.steps);
  const confirmedTile = canRun && (!editing || (confirm?.fromPreview && matchesSaved(confirm.action))) && deckActionTile(confirm?.action, audioTarget, Math.max(savedRevision ?? -1, announcedRevision), scene);
  const linkSelection = message?.selection;
  const linkTile = deckActionTile(linkSelection, audioTarget, savedRevision, scene);
  const linkCurrent = !message?.links || (canRun && linkSelection.generation_token === sceneGeneration && linkTile &&
    (!editing || JSON.stringify(linkTile) === JSON.stringify(savedTile(linkSelection))));
  useEffect(() => {
    if (!linkCurrent) setMessage(null);
  }, [linkCurrent]);
  const navigate = useCallback((id) => {
    setScene(id);
    setTrail([]);
    setEntry(null);
    setMoveFrom(null);
  }, []);
  function resetScene() {
    setChip('');
    navigate(null);
  }

  useEffect(() => {
    if (preview && !previewTile) setPreview(null);
  }, [preview, previewTile]);

  useEffect(() => {
    if (confirm && !confirmedTile) {
      setConfirm(null);
      setMessage({ text: t(canceledAction), error: true });
    }
  }, [confirm, confirmedTile]);

  function install(document) {
    if (revisionReset(revision.current, document.revision)) setAnnouncedRevision(document.revision);
    else if (document.revision < revision.current && (document.device ?? null) === savedDevice.current) return;
    revision.current = document.revision;
    savedDevice.current = document.device ?? null;
    setSaved(document);
  }

  useEffect(() => {
    alive.current = true;
    region.current?.focus({ preventScroll: true });
    let pending;
    async function load(next, reset = false) {
      if (reset) {
        pending?.controller.abort();
        pending = null;
        revision.current = -1;
      }
      if (next <= revision.current) return;
      if (draftRef.current) {
        setSyncConflict(true);
        return;
      }
      const device = profileRef.current;
      if (pending?.device === device) {
        if (Number.isFinite(next)) pending.required = Math.max(pending.required, next);
        return;
      }
      pending?.controller.abort();
      const read = { device, controller: new AbortController(), required: -1 };
      pending = read;
      const { signal } = read.controller;
      try {
        const value = await request(profileUrl(device), { signal }, readDeckJson);
        if (signal.aborted || device !== profileRef.current) return;
        if (value.revision < revision.current && (value.device ?? null) === savedDevice.current) return;
        if (draftRef.current) setSyncConflict(value.revision > revision.current);
        else { install(value); setMessage((current) => current?.loadError ? null : current); }
        if (read.required > value.revision) {
          pending = null;
          load(read.required);
        }
      } catch (error) {
        if (!signal.aborted) setMessage({ text: error.message, error: true, loadError: true });
      } finally {
        if (pending === read) pending = null;
      }
    }
    loader.current = load;
    load(Infinity);
    const refresh = () => { if (!document.hidden && !draftRef.current) load(Infinity); };
    document.addEventListener('visibilitychange', refresh);
    return () => {
      alive.current = false;
      sending.current?.abort();
      pending?.controller.abort();
      loader.current = null;
      document.removeEventListener('visibilitychange', refresh);
    };
  }, []);

  // Each target host has its own layout: reload it whenever the target changes.
  useEffect(() => {
    if (profileRef.current === audioTarget) return;
    profileRef.current = audioTarget;
    setScene(null);
    setForegroundEvent(null);
    tracked.current = null;
    manualFor.current = null;
    setChip('');
    setTrail([]);
    setEntry(null);
    revision.current = -1;
    loader.current?.(Infinity);
  }, [audioTarget]);

  useEffect(() => {
    const stream = new EventSource(httpUrl(`${root}/events?device=${encodeURIComponent(audioTarget)}`));
    let opened = false;
    let baseline = true;
    stream.onopen = () => {
      baseline = true;
      if (opened) reconnect();
      opened = true;
    };
    stream.addEventListener?.('foreground', (event) => {
      const update = JSON.parse(event.data);
      if (update.device !== audioTarget) return;
      if (baseline) {
        tracked.current = { device: audioTarget, app: update.foreground_app?.app ?? null };
        baseline = false;
      }
      setForegroundEvent(update);
    });
    stream.onmessage = (event) => {
      const next = Number(event.data);
      if (!Number.isSafeInteger(next)) return;
      const reset = revisionReset(revision.current, next);
      setAnnouncedRevision((previous) => revisionReset(previous, next) ? next : Math.max(previous, next));
      loader.current?.(next, reset);
    };
    return () => stream.close();
  }, [audioTarget, reconnect]);

  useEffect(() => {
    if (foregroundEvent?.device !== audioTarget) return;
    const previous = tracked.current;
    const current = foreground?.app ?? null;
    tracked.current = { device: audioTarget, app: current };
    if (previous?.device !== audioTarget || !layout || !canRun) return;
    const manual = manualFor.current?.device === audioTarget && manualFor.current.app === current;
    if (!manual) manualFor.current = null;
    const next = autoScene(previous.app, current, manual, editing || paused || layout.auto_switch === false, layout.scenes);
    if (next && next !== activeSceneId) {
      navigate(next);
      if (layout.scenes.find((item) => item.id === next)?.folder) {
        setTrail([layout.scenes.find((item) => !item.folder).id]);
      }
      setChip(foreground.name || current);
      void activate(next);
    }
  }, [audioTarget, foregroundEvent, foreground, layout, canRun, editing, paused, activeSceneId, navigate, activate]);

  useEffect(() => {
    setFeedback({});
    if (!activeSceneId || !feedbackKey || savedRevision == null || editing) return undefined;
    const controller = new AbortController();
    let pending = false;
    async function poll() {
      if (controller.signal.aborted || pending || document.hidden) return;
      pending = true;
      try {
        const result = await request(`${root}/feedback`, { method: 'POST', signal: controller.signal, timeoutMs: 4500,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ revision: savedRevision, scene: activeSceneId, slots: feedbackKey.split(',').map(Number),
            ...(profileDevice ? { target: profileDevice } : {}) }) });
        if (!controller.signal.aborted) setFeedback(result.values);
      } catch {
        if (!controller.signal.aborted) setFeedback({});
      } finally {
        pending = false;
      }
    }
    poll();
    const timer = setInterval(poll, 2500);
    return () => { controller.abort(); clearInterval(timer); };
  }, [activeSceneId, feedbackKey, savedRevision, editing, profileDevice]);

  function setZen(value) {
    saveZen(value, true);
  }

  // Zen fades its restore button after a few idle seconds; any touch brings it back.
  useEffect(() => {
    setZenIdle(false);
    if (!zen || editing) return undefined;
    let timer;
    const events = ['pointerdown', 'pointermove', 'keydown', 'focusin'];
    function wake() {
      setZenIdle(false);
      clearTimeout(timer);
      timer = setTimeout(() => setZenIdle(true), 3000);
    }
    wake();
    for (const event of events) document.addEventListener(event, wake, { passive: true });
    return () => {
      clearTimeout(timer);
      for (const event of events) document.removeEventListener(event, wake);
    };
  }, [zen, editing]);

  useEffect(() => {
    if (!message || message.error || message.links) return undefined;
    const timer = setTimeout(() => setMessage(null), 2200);
    return () => clearTimeout(timer);
  }, [message]);

  useEffect(() => {
    if (!sceneNotice) return undefined;
    const timer = setTimeout(() => setSceneNotice(''), 4500);
    return () => clearTimeout(timer);
  }, [sceneNotice]);

  function leave() {
    close();
  }
  function back() {
    if (!trail.length) return;
    manualFor.current = { device: audioTarget, app: foreground?.app };
    setChip('');
    const id = trail.at(-1);
    setScene(id);
    setTrail(trail.slice(0, -1));
    setEntry(null);
    void activate(id, true);
  }
  function changePage(id) {
    if (!editing && !canRun) return;
    manualFor.current = { device: audioTarget, app: foreground?.app };
    setChip('');
    navigate(id);
    if (!draftRef.current) void activate(id, true);
  }
  function handleKeys(event) {
    if (tasksOpen || pluginsOpen || profilesOpen || event.defaultPrevented || event.target.closest('input, select, textarea, dialog, [role="dialog"]')) return;
    if (event.key === 'Escape' && confirm === null) {
      if (editing && entry !== null) setEntry(null);
      else if (editing) return;
      else if (zen) setZen(false);
      else if (trail.length) back();
      else leave();
    }
    if (!draft && !trail.length && ['ArrowLeft', 'ArrowRight'].includes(event.key) && list.length > 1) {
      event.preventDefault();
      const index = Math.max(0, list.findIndex((item) => item.id === scene?.id));
      changePage(list[(index + list.length + (event.key === 'ArrowLeft' ? -1 : 1)) % list.length].id);
    }
  }

  function setEditor(value) {
    draftRef.current = value;
    setDraft(value);
  }
  function updateScene(value) {
    setEditor({ ...draft, scenes: draft.scenes.map((item) => item.id === value.id ? value : item) });
  }
  function changeTile(index, tile, current = scene) {
    const tiles = Array.from({ length: Math.max(current.tiles.length, index + 1) }, (_, n) => current.tiles[n] ?? null);
    tiles[index] = tile;
    return { ...current, tiles };
  }
  function editTile(sceneId, index, next) {
    const current = draftRef.current;
    const edited = current?.scenes.find((item) => item.id === sceneId);
    if (!edited?.tiles[index]) return;
    const tile = typeof next === 'function' ? next(edited.tiles[index]) : next;
    const updated = changeTile(index, tile, edited);
    if (!fitsDeckGrid(updated)) return;
    setEditor({ ...current, scenes: current.scenes.map((item) => item.id === sceneId ? updated : item) });
  }
  function moveTile(from, to) {
    if (from == null || to == null || from === to) return;
    const moved = changeTile(to, scene.tiles[from] ?? null, changeTile(from, scene.tiles[to] ?? null));
    if (!fitsDeckGrid(moved)) {
      reportError(t('宽键需要同一行右侧有空位'));
      return;
    }
    updateScene(moved);
    setEntry(to);
  }
  function newScene(folder = false) {
    const id = Array.from(crypto.getRandomValues(new Uint32Array(3)), (item) => item.toString(36)).join('-');
    return { id, title: folder ? t('文件夹') : t('新场景'), folder, grid: '3x2', tiles: [] };
  }
  function addScene(template, installed) {
    if (draft.scenes.length >= 16) return;
    const blank = newScene();
    const page = template ? fromTemplate(template, blank.id, draft.scenes, installed) : blank;
    setEditor({ ...draft, scenes: [...draft.scenes, page] });
    changePage(page.id);
  }
  function addFolder(makeTile) {
    if (draft.scenes.length >= 16) return;
    const page = newScene(true);
    setEditor({ ...draft, scenes: [...draft.scenes.map((item) =>
      item.id === scene.id ? changeTile(entry, makeTile(page.id)) : item), page] });
  }
  function removeScene() {
    const scenes = draft.scenes.filter((item) => item.id !== scene.id).map((item) => ({
      ...item, tiles: item.tiles.map((tile) => tile?.page === scene.id ? null : tile),
    }));
    setEditor({ ...draft, scenes });
    changePage(scenes.find((item) => !item.folder).id);
  }

  async function loadLatest() {
    const value = await request(profileUrl(profileRef.current), {}, readDeckJson);
    install(value);
    setSyncConflict(false);
  }
  async function cancelEdit() {
    setEditor(null);
    setEntry(null);
    setMoveFrom(null);
    try { await loadLatest(); } catch (error) { setMessage({ text: error.message, error: true }); }
  }
  async function save() {
    if (busy || syncConflict) return;
    setBusy(true);
    setMessage(null);
    try {
      const value = await request(profileUrl(profileRef.current), { method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: '{"revision":' + saved.revision + ',"layout":' + layoutJson(draft) + '}' }, readDeckJson);
      install(value);
      if (value.playlist_removed) setMessage({ text: t('已从场景进入动作中移除“打开歌单”') });
      setSyncConflict(false);
      setEditor(null);
      setEntry(null);
      setMoveFrom(null);
    } catch (error) {
      setMessage({ text: error.message, error: true });
    } finally { setBusy(false); }
  }
  function exportLayout() {
    let json;
    try { json = layoutJson(layout); }
    catch (error) { reportError(error.message); return; }
    const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `vitals-deck-${fileSlug(target.name)}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function importLayout(file) {
    if (!file) return;
    try {
      if (file.size > layoutLimit) throw new Error(t('Deck 布局超过大小限制'));
      setEditor(await request(`${root}/validate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: await file.text() }, readDeckJson));
      navigate(null);
      setProfilesOpen(false);
      setZen(false);
      setMessage(null);
    } catch {
      setMessage({ text: t('无法导入此 Deck 布局。'), error: true });
    } finally { fileInput.current.value = ''; }
  }

  async function cloneFrom(device) {
    if (busy) return;
    setBusy(true);
    try {
      const value = await request(profileUrl(device), {}, readDeckJson);
      setEditor(value.layout);
      navigate(null);
      setProfilesOpen(false);
      setZen(false);
      setMessage({ text: t('已复制到编辑器，保存后生效') });
    } catch (error) {
      setMessage({ text: error.message, error: true });
    } finally { setBusy(false); }
  }
  async function resetProfile() {
    if (busy) return;
    setBusy(true);
    try {
      await request(`${root}/profiles/${encodeURIComponent(profileRef.current)}?revision=${saved.revision}`, { method: 'DELETE' });
      revision.current = -1;
      await loadLatest();
      navigate(null);
      setProfilesOpen(false);
      setMessage({ text: t('已恢复共享布局') });
    } catch (error) {
      setMessage({ text: error.message, error: true });
    } finally { setBusy(false); }
  }
  function startEditing() {
    setMessage(null);
    setZen(false);
    setEditor(saved.layout);
  }

  function clearHold() {
    clearTimeout(hold.current?.timer);
    hold.current = null;
  }
  useEffect(() => clearHold, [audioTarget, scene?.id, savedRevision]);
  function showPreview(index) {
    clearHold();
    setPreview({ target: audioTarget, revision: savedRevision, scene: scene.id, slot: index });
  }
  function previewGesture(index, tile) {
    if (editing || !tile?.steps.length) return {};
    function showTouchPreview(gesture) {
      suppressTap.current = gesture;
      swipe.current = null;
      showPreview(index);
    }
    return {
      onContextMenu(event) {
        event.preventDefault();
        if (hold.current?.button === event.currentTarget) showTouchPreview(hold.current);
        else showPreview(index);
      },
      onPointerDown(event) {
        clearHold();
        if (event.pointerType !== 'touch' || !event.isPrimary) return;
        const gesture = { button: event.currentTarget, id: event.pointerId, x: event.clientX, y: event.clientY };
        gesture.timer = setTimeout(() => showTouchPreview(gesture), 450);
        hold.current = gesture;
      },
      onPointerMove(event) {
        if (hold.current && Math.hypot(event.clientX - hold.current.x, event.clientY - hold.current.y) > 8) clearHold();
      },
      onPointerLeave: clearHold, onPointerCancel: clearHold, onPointerUp: clearHold,
    };
  }

  function pressTile(index, tile, fromPreview = false) {
    if (draft && !fromPreview) {
      if (moveFrom !== null) {
        moveTile(moveFrom, index);
        setMoveFrom(null);
      } else {
        if (!tile) updateScene(changeTile(index, freshTile()));
        setEntry(index);
      }
      return;
    }
    if (!tile || busy || !canRun) return;
    if (tile.live === 'ai_tasks') {
      setTasksOpen(true);
      return;
    }
    const reason = tileBlockReason(tile, eligibility);
    if (reason) {
      reportError(t(reason));
      return;
    }
    if (tile.kind === 'folder') {
      setTrail([...trail.slice(-15), scene.id]);
      setScene(tile.page);
      manualFor.current = { device: audioTarget, app: foreground?.app };
      setChip('');
      void activate(tile.page, true);
      return;
    }
    const action = { target: audioTarget, revision: savedRevision, scene: scene.id, slot: index };
    if (tile.steps.some((step) => step.action.id === 'desktop' && step.action.params.action === 'lock')) {
      setConfirm({ action, name: target.name, fromPreview });
      return;
    }
    startRun(action, tile, fromPreview);
  }

  function startRun(action, tile, fromPreview) {
    if (tile.steps.some((step) => step.action.id === 'clipboard')) {
      // Read during the tap so iOS keeps the user-gesture permission.
      const pending = navigator.clipboard?.readText?.().catch(() => null) ?? Promise.resolve(null);
      run({ ...action, clipboard: pending }, fromPreview);
      return;
    }
    if (tile.steps.length) run(action, fromPreview);
  }

  async function run(action, fromPreview = false) {
    const tile = deckActionTile(action, currentTarget.current, Math.max(revision.current, announcedRevision), scene);
    if (!tile || (draftRef.current && !(fromPreview && matchesSaved(action)))) {
      setMessage({ text: t(canceledAction), error: true });
      return;
    }
    if (sending.current || busy) return;
    function checkEligibility() {
      const latest = execution.current;
      if (!alive.current || !deckActionTile(action, currentTarget.current,
        Math.max(revision.current, latest.announcedRevision), latest.scene)) throw new Error(t(canceledAction));
      const reason = tileBlockReason(tile, latest.eligibility);
      if (reason) throw new Error(t(reason));
    }
    const controller = new AbortController();
    sending.current = controller;
    setBusy(true);
    setMessage(null);
    let generation;
    try {
      checkEligibility();
      const { clipboard: clipboardRead, ...payload } = action;
      const linkSelection = { ...payload, generation_token: sceneGeneration };
      const clipboard = clipboardRead ? await clipboardRead : undefined;
      if (clipboardRead && typeof clipboard !== 'string') throw new Error(t('无法读取剪贴板，请允许访问后重试。'));
      if (clipboardRead && (!clipboard || clipboard.length > 40000 || [...clipboard].length > 20000)) throw new Error(t('剪贴板内容为空或过长'));
      async function call(step) {
        checkEligibility();
        const result = await request(`${root}/run`, { method: 'POST', timeoutMs: 75_000, signal: controller.signal,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ ...payload, step, generation: generation ?? sceneGeneration, ...(clipboard !== undefined ? { clipboard } : {}) }) });
        generation = step + 1 < tile.steps.length ? result.generation : undefined;
        return applyEffects(result.results, checkEligibility, linkSelection);
      }
      if (tile.steps.length > 1) {
        for (const step of tile.steps.keys()) {
          if (!(await call(step))) return;
        }
      } else {
        if (!(await call(undefined))) return;
      }
      if (alive.current) {
        refreshTarget();
        setMessage((current) => current ?? { text: t('动作已执行') });
      }
    } catch (error) {
      if (error.status === 409 && error.detail === 'stale') {
        resetScene();
        reconnect();
      }
      if (!controller.signal.aborted) setMessage({
        text: error.status === 409 && error.detail === 'busy' ? t('该设备正在执行 Deck 动作')
          : error.detail === 'stale' ? t('场景已更改') : error.message, error: true,
      });
    } finally {
      if (generation) {
        // A local guard or client effect stopped the chain between steps.
        // If the hub is unreachable its reservation expires on its own.
        await sendJson('POST', `${root}/run/cancel`, { target: action.target, generation },
          { timeoutMs: 2000 }).catch(() => {});
      }
      sending.current = null;
      if (alive.current) setBusy(false);
    }
  }

  async function applyEffects(results = [], checkEligibility, selection) {
    for (const effect of results) {
      if (!alive.current || currentTarget.current !== audioTarget) return false;
      checkEligibility?.();
      if (effect.effect === 'focus') {
        const timer = execution.current.eligibility.focus;
        if (!timer?.available) throw new Error(t('未同步'));
        await timer.control(effect.action, effect.minutes);
      }
      if (effect.effect === 'screenshot' && !(await screenshot.current?.open())) {
        if (alive.current) reportError(t('未收到有效截图，请重试。'));
        return false;
      }
      if (effect.effect === 'link' && selection) {
        setMessage((current) => ({
          selection, links: current?.selection === selection ? [...current.links, effect.id] : [effect.id],
        }));
      }
      if (effect.effect === 'opened') {
        setMessage((current) => current?.links ? current : { text: t('已在 {p1} 上打开', { p1: target.name }) });
      }
    }
    return true;
  }

  function refreshTarget() {
    if (localTarget) {
      refreshAudio();
      media.reload();
    }
    refreshDevices();
  }

  async function completeScene(result) {
    await applyEffects(result.results);
    if (!alive.current || profileRef.current !== audioTarget) return;
    if (result.enter_error) reportError(t('进入场景时，第 {p1} 步失败：{p2}', {
      p1: result.enter_error.step + 1, p2: t(enterDetails[result.enter_error.detail] ?? result.enter_error.detail),
    }));
    const failed = result.restore?.filter((entry) => entry.status === 'failed').map(({ field, app, detail }) => {
      const label = t(restoreLabels[field] ?? '设置');
      const setting = app ? t('{p1} · {p2}', { p1: app, p2: label }) : label;
      return enterDetails[detail] ? t('{p1} · {p2}', { p1: setting, p2: t(enterDetails[detail]) }) : setting;
    });
    const notices = new Set(result.results?.filter(entry => entry.status === 'skipped' && entry.detail)
      .map(entry => t(entry.detail)));
    if (failed?.length) notices.add(t('未能恢复：{p1}', { p1: new Intl.ListFormat(getLocale()).format([...new Set(failed)]) }));
    setSceneNotice([...notices].join(' · '));
    refreshTarget();
  }

  const currentIndex = list.findIndex((item) => item.id === scene?.id);
  const adjacent = (step) => {
    if (list.length > 1) changePage(list[(Math.max(0, currentIndex) + list.length + step) % list.length].id);
  };

  function startSwipe(event) {
    if (!editing && event.pointerType === 'touch' && event.isPrimary) {
      skipSwipeClick.current = 0;
      swipe.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
    }
  }

  function endSwipe(event) {
    const start = swipe.current;
    swipe.current = null;
    if (!start || start.id !== event.pointerId || list.length < 2) return;
    const dx = event.clientX - start.x;
    if (Math.abs(dx) <= 60 || Math.abs(dx) <= Math.abs(event.clientY - start.y)) return;
    skipSwipeClick.current = performance.now() + 420;
    adjacent(dx < 0 ? 1 : -1);
  }

  const otherDevices = [hub, ...devices].filter((device) => device.device_id !== audioTarget)
    .map((device) => ({ device_id: device.device_id, name: device.name }));
  const profileStatus = { inherited: profilesSupported && saved.source && saved.source !== saved.device, source: saved?.source };

  return <section className="deck-view" ref={region} tabIndex={-1} autoFocus
    aria-label="Vitals Deck" onKeyDown={handleKeys} data-desktop={desktopPlatform} data-zen={zen && !editing}>
    <div className="deck-body" inert={ambient || undefined} style={{ '--deck-cols': columns, '--deck-rows': rows }}>
      {zen && !editing ? <div className="deck-zen-corner" data-idle={zenIdle}>
        {chip ? <span className="deck-folder-crumb deck-zen-auto" role="status">{t('自动 · {p1}', { p1: chip })}</span>
          : scene && list.length > 1 && !trail.length && <span className="deck-zen-scene">{t(scene.title)}</span>}
        {trail.length > 0 && <IconButton label={t('返回上一级')} onClick={back}><ArrowLeft size={17} /></IconButton>}
        <IconButton label={t('退出沉浸模式')} onClick={() => setZen(false)}><Minimize2 size={17} /></IconButton>
      </div> : <header className="deck-toolbar">
        <div className="deck-brand">
          <span className="deck-brand-mark" aria-hidden="true"><Grip size={18} /></span>
          <h1>Vitals Deck</h1>
          {chip && <span className="deck-folder-crumb deck-auto-chip" role="status">{t('自动 · {p1}', { p1: chip })}</span>}
        </div>
        {scene && <div className="deck-scenes">
          {trail.length > 0 && <IconButton label={t('返回上一级')} onClick={back}><ArrowLeft size={16} /></IconButton>}
          {!trail.length && list.length > 1 && <IconButton label={t('上一场景')} onClick={() => adjacent(-1)}><ChevronLeft size={16} /></IconButton>}
          <SceneRail list={list} scene={scene} trail={trail} onSelect={changePage} />
          {!trail.length && list.length > 1 && <IconButton label={t('下一场景')} onClick={() => adjacent(1)}><ChevronRight size={16} /></IconButton>}
        </div>}
        <div className="deck-toolbar-right">
          <label className="deck-target">
            <span className="deck-target-dot" data-ready={canRun} aria-hidden="true" />
            <span className="deck-target-label">{t('目标主机')}</span>
            <select aria-label={t('目标主机')} value={audioTarget}
              disabled={busy || editing} onChange={(event) => setSelection(event.target.value)}>
              {[hub, ...devices.filter((device) => device.online), ...(target.statusUnknown ? [target] : [])].map((device) =>
                <option key={device.device_id} value={device.device_id}>{device.name}</option>)}
            </select>
          </label>
          <div className="deck-toolbar-actions">
            <IconButton label={t('暂停自动切换')} aria-pressed={paused} onClick={togglePause}><Pause size={16} /></IconButton>
            <IconButton label={t('设备布局')} aria-haspopup="dialog" disabled={!saved || !layoutReady} onClick={() => setProfilesOpen(true)}>
              <Layers size={17} aria-hidden="true" />
            </IconButton>
            <IconButton label={t('Deck 插件')} aria-haspopup="dialog" onClick={() => setPluginsOpen(true)}>
              <Plug size={17} aria-hidden="true" />
            </IconButton>
            {saved && (draft ? <>
              <Button className="primary-button" disabled={busy || syncConflict} onClick={save}><Check size={16} />{t('保存')}</Button>
              <Button disabled={busy} onClick={cancelEdit}>{t('取消')}</Button>
            </> : <IconButton label={t('编辑 Deck')} disabled={busy || !layoutReady} onClick={startEditing}><Pencil size={17} /></IconButton>)}
            {!draft && <IconButton label={t('沉浸模式')} onClick={() => setZen(true)}><Maximize2 size={17} /></IconButton>}
            <IconButton label={t('退出 Deck')} onClick={leave}><X size={19} /></IconButton>
          </div>
        </div>
        <input ref={fileInput} type="file" accept=".json,application/json" hidden onChange={(event) => importLayout(event.target.files[0])} />
      </header>}
      {target.statusUnknown && <p className="feedback" role="status">{t('暂时无法确认 {p1} 的状态，设备操作已暂停。', { p1: target.name })}</p>}
      {keysBlocked && !(zen && !editing) && <p className="feedback deck-permission-notice" role="status" data-tone="warm">
        {t(keyboardNotices[blockReason], { p1: target.name })}</p>}
      {scene ? <>
        {draft && <SceneEditor key={scene.id} scene={scene} set={updateScene} add={addScene} remove={removeScene}
          layout={draft}
          target={target} foreground={foreground} catalog={catalog} audio={audio}
          canAdd={draft.scenes.length < 16} canRemove={scene.folder || draft.scenes.filter((item) => !item.folder).length > 1}
          hasFolder={draft.scenes.some((item) => item.tiles.some((tile) => tile?.page === scene.id))} />}
        {syncConflict && draft && <p className="feedback" role="status">{t('Deck 已在另一台设备修改，请重新载入后再保存')}
          <Button onClick={cancelEdit}>{t('重新载入')}</Button></p>}
        <div className="deck-layout" data-editing={editing} data-has-editor={editing && entry !== null}>
          <div className="deck-stage">
            <div className="deck-board">
              <div className="deck-grid" onPointerDownCapture={() => { suppressTap.current = null; }} onPointerDown={startSwipe} onPointerUp={endSwipe}
                onPointerCancel={() => { swipe.current = null; }} onClickCapture={(event) => {
                  if (event.detail && performance.now() < skipSwipeClick.current) {
                    event.preventDefault();
                    event.stopPropagation();
                  }
                }}>
                {deckSlots(scene).map((index) => {
                  const tile = scene.tiles[index];
                  const state = tileState(tile, { sample: localTarget ? sample : target.snapshot, audio,
                    media: targetTrack, focus, ai, feedback: feedback[index], peripherals, system });
                  const label = tile ? labelFor(tile, layout, catalog) : t('添加按键');
                  const taskKey = tile?.live === 'ai_tasks';
                  const isButton = editing || taskKey || tile?.kind === 'folder' || Boolean(tile?.steps.length);
                  const classes = 'deck-key';
                  const rich = Boolean(state.readings) || undefined;
                  const hasLed = tile && (tile.kind === 'toggle' || Boolean(tile.feedback));
                  const warning = state.warning || undefined;
                  const reason = !editing && tileBlockReason(tile, eligibility);
                  const blocked = (!editing && keysBlocked && usesKeyboard(tile)) || reason === recordingPermission;
                  const message = reason ? t(reason) : warning;
                  const title = message ? `${label} · ${message}` : label;
                  const content = <>
                    {blocked ? <span className="deck-key-led" data-tone="warm" data-permission="blocked" aria-hidden="true" />
                      : hasLed && <span className="deck-key-led" data-active={Boolean(state.active)} aria-hidden="true" />}
                    {state.readings ? <LiveReadout tile={tile} title={label} readings={state.readings} preview={editing} hidden={ambient || tasksOpen} /> : state.value ? <>
                      <div className="deck-key-metric-top"><KeyIcon tile={tile} state={state} deviceId={audioTarget} appIcons={appIcons} /></div>
                      <div className="deck-key-reading"><strong className="deck-key-value numeric">{state.value}</strong>
                        <span className="deck-key-name">{label}</span></div>
                    </> : <>
                      <KeyIcon tile={tile} state={state} deviceId={audioTarget} appIcons={appIcons} />
                      {warning ? <div className="deck-key-reading">
                        <span className="deck-key-name">{label}</span>
                        <span className="deck-key-warning">{warning}</span>
                      </div> : (tile || editing) && <span className="deck-key-name">{label}</span>}
                    </>}
                  </>;
                  const hasCover = CUSTOM_ICON_RE.test(tile?.icon || '') || undefined;
                  return <div key={index} data-deck-slot={index} className="deck-slot" data-span={tile?.span ?? 1}
                    data-selected={editing && entry === index}>
                    {isButton ? <button type="button" className={classes} title={title} aria-haspopup={!editing && taskKey ? 'dialog' : undefined}
                      data-deck-color={tile?.color || 'slate'} data-kind={tile?.kind} data-active={Boolean(state.active)} data-selected={editing && entry === index}
                      data-empty={!tile} data-has-cover={hasCover} data-rich={rich} data-warning={Boolean(warning) || undefined} disabled={!editing && ((reason && !blocked) || busy || !canRun)} aria-description={blocked ? message : undefined} aria-pressed={tile?.kind === 'toggle' ? Boolean(state.active) : undefined}
                      {...previewGesture(index, tile)} onClick={(event) => {
                        const held = suppressTap.current;
                        suppressTap.current = null;
                        if (event.detail && held?.button === event.currentTarget &&
                            (event.nativeEvent.pointerId == null || held.id === event.nativeEvent.pointerId)) return;
                        if (taskKey) event.currentTarget.focus({ preventScroll: true });
                        pressTile(index, tile);
                      }}>{content}</button>
                      : <div className={classes} title={warning ? title : undefined} data-empty={!tile} data-has-cover={hasCover} data-rich={rich}
                        data-warning={Boolean(warning) || undefined} data-kind={tile?.kind} data-deck-color={tile?.color || 'slate'} data-active={Boolean(state.active)}>{content}</div>}
                    {editing && tile && <button className="deck-grip" type="button" aria-label={t('移动按键')} aria-pressed={moveFrom === index}
                      onClick={() => {
                        if (!skipDragClick.current) setMoveFrom(moveFrom === index ? null : index);
                        skipDragClick.current = false;
                      }}
                      onPointerDown={(event) => {
                        skipDragClick.current = false;
                        drag.current = { index, x: event.clientX, y: event.clientY };
                        event.currentTarget.setPointerCapture(event.pointerId);
                      }}
                      onPointerCancel={() => { drag.current = null; }}
                      onPointerUp={(event) => {
                        const start = drag.current;
                        drag.current = null;
                        if (!start || Math.hypot(start.x - event.clientX, start.y - event.clientY) < 8) return;
                        skipDragClick.current = true;
                        const end = document.elementFromPoint(event.clientX, event.clientY)?.closest('[data-deck-slot]');
                        if (end) moveTile(start.index, Number(end.dataset.deckSlot));
                      }}><Grip size={15} /></button>}
                  </div>;
                })}
              </div>
            </div>
            {zen && !editing && !trail.length && list.length > 1 && <div className="deck-zen-dots" role="group" aria-label={t('场景')}>
              {list.map((item) => <button type="button" key={item.id} aria-label={t(item.title)} aria-pressed={item.id === scene.id}
                onClick={() => changePage(item.id)}><span /></button>)}
            </div>}
          </div>
          {editing && entry !== null && scene.tiles[entry] && <>
            <div className="deck-editor-scrim" aria-hidden="true" />
            <TileEditor key={`${scene.id}:${entry}`} tile={scene.tiles[entry]} scene={scene} scenes={draft.scenes}
              set={(tile) => editTile(scene.id, entry, tile)} ensureFolder={addFolder} catalog={catalog} audio={audio}
              canExpand={entry % columns < columns - 1 && !scene.tiles[entry + 1]} platform={target.platform ?? target.os} target={target}
              onPreview={() => showPreview(entry)} onClose={() => setEntry(null)} onRemove={() => { updateScene(changeTile(entry, null)); setEntry(null); }} />
          </>}
        </div>
      </> : sceneFailed ? <div className="deck-loading">
        <Button onClick={reconnect}>{t('无法确认当前场景，重试')}</Button>
      </div> : !message && <p className="deck-loading" role="status">{t('正在加载 Deck…')}</p>}
      <DeckTouchStrip key={audioTarget} deviceId={audioTarget} target={target} track={targetTrack} faders={faders} reportError={reportError} disabled={!canRun} updating={audioUpdating}
        onMediaChange={localTarget ? media.reload : refreshDevices} visible={!ambient} />
      {((message && linkCurrent) || sceneNotice) && <div className={`deck-toast ${message?.error ? 'is-error' : ''}`}>
        {message && linkCurrent && <div className="deck-toast-line" role={message.error ? 'alert' : 'status'}>
        {!message.error && <Check size={14} aria-hidden="true" />}
        {message.links ? <div className="deck-toast-links flex flex-wrap gap-2">{message.links.map((id, index) =>
          <a key={index} href={httpUrl(`${root}/launchers/${encodeURIComponent(id)}/open?${new URLSearchParams(message.selection)}`).href}
            target="_blank" rel="noreferrer">{t('打开启动链接')}
            {message.links.length > 1 && ` ${catalog?.launchers?.find((item) => item.id === id)?.name || index + 1}`}
          </a>)}</div> : <span>{message.text}</span>}
        </div>}
        {sceneNotice && <span className="muted" role="status">{sceneNotice}</span>}
      </div>}
      <div className="deck-screenshot">
        <ScreenshotControl key={audioTarget} deviceId={localTarget ? null : audioTarget} deviceName={target.name} controlRef={screenshot} disabled={!canRun} />
      </div>
      <AnimatePresence>
        {previewTile && <DeckPreview
          selection={preview} draftTile={matchesSaved(preview) ? null : previewTile}
          eligibilityKey={JSON.stringify(previewTile.steps.filter(({ action }) => action.id !== 'focus')
            .map(({ action }) => stepBlockReason(action, eligibility)))}
          canRun={canRun && !busy && !tileBlockReason(previewTile, eligibility)} onClose={() => setPreview(null)}
          onRun={() => { setPreview(null); pressTile(preview.slot, savedTile(preview), true); }} />}
        {profilesOpen && <DeckProfiles key="profiles" close={() => setProfilesOpen(false)} device={target}
          ambientMinutes={ambientMinutes} onAmbientMinutes={onAmbientMinutes}
          autoSwitch={layout?.auto_switch !== false} onAutoSwitch={(auto_switch) => {
            setEditor({ ...layout, auto_switch });
            setProfilesOpen(false);
            setZen(false);
          }}
          sources={otherDevices} status={profileStatus} supported={profilesSupported} busy={busy}
          onExport={exportLayout} onImport={() => fileInput.current?.click()} onClone={cloneFrom} onReset={resetProfile} />}
        {pluginsOpen && <DeckPlugins key="plugins" close={() => setPluginsOpen(false)} onChange={refreshCatalog} />}
        {confirmedTile && <Modal key="lock" id={confirmationId} title={t('确认锁定屏幕')} onClose={() => setConfirm(null)}>
          <p>{t('要锁定 {p1} 吗？', { p1: confirm.name })}</p>
          <div className="deck-editor-actions">
            <Button onClick={() => setConfirm(null)}>{t('取消')}</Button>
            <Button onClick={() => { setConfirm(null); startRun(confirm.action, confirmedTile, confirm.fromPreview); }}>{t('确认锁定屏幕')}</Button>
          </div>
        </Modal>}
      </AnimatePresence>
    </div>
    {tasksOpen && <DeckTaskSheets hostName={hub.name} offline={hubOffline || hub.online === false} onClose={() => setTasksOpen(false)} />}
    {ambient && <DeckAmbient track={targetTrack} calendar={calendar}
      peripherals={ambientPeripherals} lowBatteries={lowBatteries}
      sample={ambientSample} alerts={ambientSample?.active_alerts} />}
  </section>;
}
