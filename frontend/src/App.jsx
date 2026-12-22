import { t } from './i18n/messages.js';
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { AnimatePresence, MotionConfig, motion, useReducedMotion } from 'framer-motion';
import { Activity, Grid2X2, Inbox, LayoutGrid, RefreshCw, Search, Settings, SlidersHorizontal, Sparkles } from 'lucide-react';
import { AppearanceDialog, AppearanceFrame, OverviewSettings, useAppearance } from './appearance.jsx';
import { ClockDialog, FocusNotice, HeaderClock } from './Clock.jsx';
import ControlPage, { PlayerOverlay } from './ControlPage.jsx';
import { usePowerControls } from './HostControls.jsx';
import MonitorPage from './MonitorPage.jsx';
import ScratchpadPage from './ScratchpadPage.jsx';
import TodayPage from './TodayPage.jsx';
import QuickJump, { useJumpShortcut } from './QuickJump.jsx';
import { Button, IconButton, Modal, Segmented } from './ui.jsx';
import { useTelemetry } from './useTelemetry.js';
import { useAiSettings } from './useAiSettings.js';
import { useMedia } from './useMedia.js';
import { useFocusTimer } from './useFocusTimer.js';
import useOverviewResource from './useOverviewResource.js';
import { controlDevice, HUB_DEVICE_ID, reportedDevices, viewedDevice, viewedDeviceHeaders } from './controlDevice.js';
import { request, sendJson } from './api.js';
import { useI18n } from './i18n/index.jsx';
import DesktopChrome, { desktopPlatform, dragDesktop } from './DesktopChrome.jsx';
import DownloadToast from './DownloadToast.jsx';
import { SectionBoundary } from './ErrorBoundary.jsx';
import { lazyWithRetry } from './lazyWithRetry.js';
import useDeckAmbientPreference from './useDeckAmbientPreference.js';
import './desktopChrome.css';

const AiChat = lazyWithRetry(() => import('./AiChat.jsx'), 'AiChat');
const SetupWizard = lazyWithRetry(() => import('./SetupWizard.jsx'), 'SetupWizard');
const DeckPage = lazyWithRetry(() => import('./DeckPage.jsx'), 'DeckPage');
const noAliases = {};
const setupWizardKey = 'vitals.setup-wizard.seen';
const views = [
  { value: 'today', Icon: LayoutGrid, get label() { return t('今日概览'); } },
  { value: 'control', Icon: SlidersHorizontal, get label() { return t('控制'); } },
  { value: 'scratchpad', Icon: Inbox, get label() { return t('中转站'); } },
];
const navigation = views.map(view => ({
  value: view.value, get label() { return <><view.Icon size={16} aria-hidden="true" />{view.label}</>; },
}));

function useHostUpdate(host) {
  const initial = useRef(null);
  const [available, setAvailable] = useState(false);
  useEffect(() => {
    if (!host?.version) return;
    if (!initial.current) {
      initial.current = host;
    } else if (host.version !== initial.current.version ||
      (host.build_id && initial.current.build_id && host.build_id !== initial.current.build_id)) {
      setAvailable(true);
    } else if (!initial.current.build_id && host.build_id) {
      initial.current = host;
    }
  }, [host]);
  return available;
}

function setupWizardSeen() {
  try {
    return localStorage.getItem(setupWizardKey) === 'true';
  } catch {
    return false;
  }
}

function rememberSetupWizard() {
  try {
    const previous = localStorage.getItem(setupWizardKey);
    localStorage.setItem(setupWizardKey, 'true');
    return () => {
      if (previous === null) localStorage.removeItem(setupWizardKey);
    };
  } catch {
    // 存储不可用时仍可以使用设置向导。
    return () => {};
  }
}

export default function App() {
  useI18n();
  const [view, setView] = useState('today');
  const [player, setPlayer] = useState({ open: false, origin: null });
  const [playerLyrics, setPlayerLyrics] = useState(true);
  const closePlayer = useCallback(() => setPlayer(state => state.open ? { ...state, open: false } : state), []);
  const finishPlayer = useCallback(() => setPlayer({ open: false, origin: null }), []);
  const [clockOpen, setClockOpen] = useState(false);
  const [deckOpen, setDeckOpen] = useState(false);
  const [jumpOpen, setJumpOpen] = useState(false);
  const [layoutOpen, setLayoutOpen] = useState(false);
  const [requestedCard, setRequestedCard] = useState(null);
  const editLayout = useCallback(() => setLayoutOpen(true), []);
  const jumpTrigger = useRef(null);
  const openJump = useCallback(() => {
    jumpTrigger.current?.focus({ preventScroll: true });
    setJumpOpen(true);
  }, []);
  useJumpShortcut(!deckOpen && !jumpOpen, openJump);
  const [monitorOpen, setMonitorOpen] = useState(false);
  const [settings, setSettings] = useState(false);
  const [settingsCategory, setSettingsCategory] = useState('appearance');
  const [wizardOpen, setWizardOpen] = useState(false);
  const [setupDesktop, setSetupDesktop] = useState(null);
  const [desktopSession, setDesktopSession] = useState(null);
  const [selectedDevice, setSelectedDevice] = useState(null);
  const [offlineNotice, setOfflineNotice] = useState('');
  const [agentActive, setAgentActive] = useState(false);
  const [scratchDraft, setScratchDraft] = useState('');
  const [scratchSending, setScratchSending] = useState(false);
  const [clipboardPending, setClipboardPending] = useState(false);
  const [deckDevice, setDeckDevice] = useState(null);
  const hostIdentity = useOverviewResource('/api/system/version', 300_000, true, 30_000);
  const hostUpdated = useHostUpdate(hostIdentity.data);
  const immersiveView = deckOpen ? 'deck' : clockOpen ? 'clock' : player.origin ? 'player' : null;
  const appearance = useAppearance(immersiveView, hostIdentity.data, Boolean(hostIdentity.data || hostIdentity.error));
  const release = appearance.updates?.result;
  const updateAvailable = appearance.preferences.autoUpdateCheck && release?.has_update;
  const { widgets, cardOrder, cardWidths, defaultDevice } = appearance.preferences;
  const [ambientMinutes, setAmbientMinutes] = useDeckAmbientPreference();
  const scratchpadOpen = !deckOpen && view === 'scratchpad';
  const calendar = useOverviewResource('/api/calendar/events', 45_000,
    !deckOpen && view === 'today' && widgets.calendar !== false);
  const { data: calendarData, read: readCalendar } = calendar;
  useEffect(() => {
    if (deckOpen && ambientMinutes > 0 && calendarData == null) void readCalendar();
  }, [deckOpen, ambientMinutes, calendarData, readCalendar]);
  const watchAgents = deckOpen || view === 'control' || (scratchpadOpen && clipboardPending) || monitorOpen || settings ||
    (view === 'today' && defaultDevice !== HUB_DEVICE_ID && (widgets.host !== false || widgets.media !== false));
  const info = useOverviewResource('/api/system/info', 60_000);
  const desktopInvoke = window.__TAURI__?.core?.invoke;
  const hubDirect = info.data?.host_session === true;
  const directHost = hubDirect && (typeof desktopInvoke !== 'function' || desktopSession?.direct_host === true);
  const canRestart = directHost && typeof desktopInvoke === 'function' && desktopSession?.managed_hub === true;
  // Header for the next agents poll comes from the previous render's selection; an immediate reload follows any change.
  const [viewed, setViewed] = useState(HUB_DEVICE_ID);
  const viewedHeaders = useMemo(() => viewedDeviceHeaders(viewed), [viewed]);
  const lastAgentRead = useRef(null);
  const agents = useOverviewResource('/api/agents', agentActive ? 250 : 2500, watchAgents, 0, viewedHeaders, lastAgentRead);
  const { read: readAgents } = agents;
  const { read: readInfo } = info;
  const refreshClipboardDevices = useCallback(() => {
    void readAgents();
    void readInfo();
  }, [readAgents, readInfo]);
  const aliasResource = useOverviewResource('/api/agents/aliases', 10_000, deckOpen || view !== 'scratchpad' || settings);
  const aliases = aliasResource.data?.aliases ?? noAliases;
  const devices = useMemo(() => reportedDevices(agents.data, aliasResource.data, agents.error),
    [agents.data, aliasResource.data, agents.error]);
  const device = useMemo(() => controlDevice(selectedDevice ?? defaultDevice, devices, aliases),
    [selectedDevice, defaultDevice, devices, aliases]);
  const onlineDevices = useMemo(() => devices.filter((item) => item.online), [devices]);
  const primaryDevice = devices.find((item) => item.device_id === defaultDevice);
  const nextViewed = viewedDevice({ clockOpen, deckOpen, deckDevice, monitorOpen, view, device, defaultDevice, primaryDevice, widgets });
  useEffect(() => setViewed(nextViewed), [nextViewed]);
  useEffect(() => {
    if (scratchpadOpen && viewed === nextViewed) refreshClipboardDevices();
  }, [scratchpadOpen, viewed, nextViewed, refreshClipboardDevices]);
  const waitingForPrimary = defaultDevice !== HUB_DEVICE_ID && !agents.data;
  // Live local telemetry only matters while Deck, the monitor or Control are showing this host, not a remote one.
  const telemetry = useTelemetry(true, { activeTelemetry: !clockOpen && (deckOpen || monitorOpen || view === 'control') && nextViewed === HUB_DEVICE_ID });
  const platform = info.data?.platform ?? telemetry.sample?.platform;
  const reportedName = info.data?.name;
  const hubName = aliases[HUB_DEVICE_ID] ?? (platform === 'macos' ? t('本机 Mac') : platform === 'windows' ? 'Windows' : t('本机'));
  const online = Boolean((info.data && !info.error) || telemetry.connection === 'online');
  const { capabilities: hubCapabilities, permissions: hubPermissions, appearance: hubAppearance, dnd: hubDnd } = info.data ?? {};
  const hubForeground = info.data?.foreground_app ?? null;
  const hub = useMemo(() => ({ device_id: HUB_DEVICE_ID, platform, name: hubName, reportedName, online, foreground_app: hubForeground,
    capabilities: hubCapabilities, permissions: hubPermissions, appearance: hubAppearance, dnd: hubDnd }),
  [platform, hubName, reportedName, online, hubCapabilities, hubPermissions, hubAppearance, hubDnd, hubForeground]);
  const power = usePowerControls((view === 'control' || monitorOpen) && !device && platform === 'windows');
  const ai = useAiSettings();
  const media = useMedia(!deckOpen && ((view === 'control' && !device) ||
    (view === 'today' && !primaryDevice && !waitingForPrimary && widgets.media !== false)));
  const focusTimer = useFocusTimer(telemetry.connection, telemetry.socketUnavailable && !info.error ? info.data : null);
  const [chat, setChat] = useState(false);
  const reduced = useReducedMotion();
  const dark = appearance.theme === 'dark';
  const { data: agentData, error: agentsError } = agents;
  useEffect(() => {
    if (!hubDirect || typeof desktopInvoke !== 'function') return undefined;
    let active = true;
    desktopInvoke('app_info').then((session) => { if (active) setDesktopSession(session); })
      .catch(() => { if (active) setDesktopSession(null); });
    return () => { active = false; };
  }, [desktopInvoke, hubDirect, settings]);
  useEffect(() => {
    if (!directHost || typeof desktopInvoke !== 'function') return undefined;
    const controller = new AbortController();
    async function checkDesktopSetup() {
      try {
        const desktop = await desktopInvoke('get_desktop_mode');
        if (controller.signal.aborted || desktop.mode !== 'hub') return;
        setSetupDesktop(desktop);
        if (setupWizardSeen()) return;
        const state = await request('/api/setup/wizard', { signal: controller.signal });
        if (controller.signal.aborted || state.initialized !== false || setupWizardSeen()) return;
        setWizardOpen(true);
      } catch {
        // 旧版桌面应用或不可用的主机配置仍可打开仪表板。
      }
    }
    checkDesktopSetup();
    return () => controller.abort();
  }, [desktopInvoke, directHost]);
  useEffect(() => {
    if (view !== 'control' || !agentData || agentsError) return;
    const id = selectedDevice ?? defaultDevice;
    const offline = agentData.devices?.find((item) => item.device_id === id && item.online === false);
    if (offline) {
      setOfflineNotice(t('{p1} 已离线，已切回本机。', { p1: aliases[id] ?? offline.name }));
      setSelectedDevice(HUB_DEVICE_ID);
      closePlayer();
    }
  }, [view, agentData, agentsError, selectedDevice, defaultDevice, aliases, closePlayer]);

  async function renameDevice(id, alias) {
    aliasResource.replace(await sendJson('PATCH', '/api/agents/aliases', { device_id: id, alias }));
  }

  async function removeDevice(id) {
    await request(`/api/agents/${encodeURIComponent(id)}`, { method: 'DELETE' });
    agents.replace({ ...agents.data, devices: (agents.data?.devices ?? []).filter((item) => item.device_id !== id) });
    aliasResource.replace({ aliases: Object.fromEntries(Object.entries(aliases).filter(([key]) => key !== id)) });
    if (defaultDevice === id) appearance.update('defaultDevice', HUB_DEVICE_ID);
    if (selectedDevice === id) chooseDevice(HUB_DEVICE_ID);
  }

  const chooseDevice = useCallback((next) => {
    setSelectedDevice(next);
    closePlayer();
    setOfflineNotice('');
  }, [closePlayer]);
  const navigate = useCallback((next, selection = null) => {
    if (next !== view) chooseDevice(selection);
    setView(next);
  }, [chooseDevice, view]);
  useLayoutEffect(() => {
    window.scrollTo({ top: 0, behavior: 'instant' });
  }, [view]);
  const openSettings = useCallback((category) => {
    setSettingsCategory(category);
    setSettings(true);
  }, []);
  const showMonitor = useCallback(() => setMonitorOpen(true), []);
  const primaryId = primaryDevice?.device_id;
  const openPrimaryMonitor = useCallback(() => {
    navigate('control', primaryId ?? HUB_DEVICE_ID);
    showMonitor();
  }, [navigate, primaryId, showMonitor]);
  const { select } = media;
  const sessionId = media.current?.session_id;
  const openPlayer = useCallback((origin, event, deviceId, playback) => {
    const opener = event.currentTarget;
    // Safari doesn't focus buttons on tap. Let the modal stack capture the actual opener.
    opener.focus({ preventScroll: true });
    setPlayer({ open: true, origin, opener, playback, deviceId, focusBodyOnOpen: event.detail > 0 });
  }, []);
  const openTodayPlayer = useCallback(event => {
    if (!primaryId) select(sessionId ?? null);
    openPlayer('today', event, primaryId);
  }, [primaryId, select, sessionId, openPlayer]);
  const controlId = device?.device_id;
  const openControlPlayer = useCallback((event, playback) =>
    openPlayer('control', event, controlId, playback), [controlId, openPlayer]);
  const playerDevice = player.deviceId && devices.find(item => item.device_id === player.deviceId);
  const openPrimaryControl = useCallback(() => {
    if (!primaryId) select(sessionId ?? null);
    navigate('control', primaryId ?? HUB_DEVICE_ID);
  }, [navigate, primaryId, select, sessionId]);
  function jumpTo({ id, card }) {
    setJumpOpen(false);
    if (card) {
      navigate('today');
      setRequestedCard(id);
    } else if (views.some(view => view.value === id)) navigate(id);
    else if (id === 'monitor') {
      showMonitor();
    } else if (id === 'deck') setDeckOpen(true);
    else if (id === 'clock') setClockOpen(true);
    else if (id === 'chat') setChat(true);
    else if (id === 'layout') editLayout();
    else openSettings(id);
  }
  function closeDeck() {
    setDeckOpen(false);
    chooseDevice(null);
  }
  function closeSettings() {
    if (!ai.settings?.enabled) setChat(false);
    setSettings(false);
  }

  function closeWizard() {
    rememberSetupWizard();
    setWizardOpen(false);
  }

  return (
    <MotionConfig reducedMotion="user">
      <AppearanceFrame appearance={appearance} systemInfo={info}>
        {!deckOpen && <>
        <header className="app-header" data-desktop={desktopPlatform} data-tauri-drag-region={desktopPlatform ? '' : undefined}
          onMouseDown={dragDesktop}>
          <div className="header-inner" data-tauri-drag-region={desktopPlatform ? '' : undefined}>
            <div className="brand">
              <span className="brand-icon" aria-hidden="true"><Activity size={26} strokeWidth={2} /></span>
              <div className="brand-name"><strong lang="en">Vitals</strong></div>
            </div>
            <nav className="header-tabs" aria-label={t('功能页面')}>
              <Segmented id="navigation" label={t('功能页面')} tabs options={navigation} value={view} onChange={navigate} />
            </nav>
            <div className="header-actions">
              <Button ref={jumpTrigger} className="jump-trigger" aria-haspopup="dialog" aria-label={t('快速跳转')}
                aria-keyshortcuts="Control+k Meta+k" title={t('快速跳转')} onClick={openJump}>
                <Search size={18} aria-hidden="true" />
                <kbd aria-hidden="true">{desktopPlatform === 'macos' || /Mac|iPhone|iPad/.test(navigator.platform)
                  ? t('快捷键 · ⌘K') : t('快捷键 · Ctrl+K')}</kbd>
              </Button>
              <IconButton label={t('打开 Vitals Deck')} onClick={() => setDeckOpen(true)}><Grid2X2 size={19} /></IconButton>
              <HeaderClock onOpen={() => setClockOpen(true)} />
              {ai.settings?.enabled && <IconButton label={t('打开 Vitals AI')} className="ai-trigger" aria-haspopup="dialog"
                onClick={() => setChat(true)}><Sparkles size={21} /></IconButton>}
              <IconButton label={t('个性化设置') + (updateAvailable ? t('（有新版本）') : '')}
                className="header-settings-button" onClick={() => openSettings('appearance')} aria-haspopup="dialog">
                <Settings size={21} aria-hidden="true" />
                {updateAvailable && <span className="header-update-dot" aria-hidden="true" />}
              </IconButton>
            </div>
          </div>
          <DesktopChrome />
        </header>
        <main className="main-content" id="main-content">
          {hostUpdated && <div className="host-update-notice" role="status">
            <Button onClick={() => window.location.reload()}><RefreshCw size={16} aria-hidden="true" />{t('Vitals 已更新，点击刷新')}</Button>
          </div>}
          <motion.section key={view} role="tabpanel" aria-labelledby={`tab-${view}`} id={`panel-${view}`}
            initial={{ opacity: 0, y: reduced ? 0 : 7 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: reduced ? 0 : 0.16 }}>
            <SectionBoundary resetKeys={[view]} onBack={view === 'today' ? undefined : () => navigate('today')}>
              {view === 'today' && <TodayPage telemetry={primaryDevice || widgets.host === false ? undefined : telemetry}
                hubOffline={telemetry.socketUnavailable} media={media} dark={dark} widgets={widgets} calendar={calendar}
                cardOrder={cardOrder} cardWidths={cardWidths} editLayout={editLayout}
                requestedCard={requestedCard} onRequestHandled={setRequestedCard}
                hub={hub} primaryDevice={primaryDevice} peripheralDeviceId={defaultDevice} waitingForPrimary={waitingForPrimary}
                openMonitor={openPrimaryMonitor} openControl={openPrimaryControl} openPlayer={openTodayPlayer}
                onOpenSettings={openSettings}
                briefingEnabled={Boolean(ai.settings?.enabled && ai.settings.configured && ai.settings.include_vitals_context)} />}
              {view === 'control' && <ControlPage media={media} open={Boolean(player.origin)}
                onOpenPlayer={openControlPlayer} hub={hub}
                sample={device ? undefined : telemetry.sample} power={power} onMonitor={showMonitor}
                devices={onlineDevices} device={device} offlineNotice={offlineNotice} onDevice={chooseDevice}
                loadingDevices={!agents.data && !agents.error} onAgentCommand={agents.retry} onAgentActivity={setAgentActive} />}
              {view === 'scratchpad' && <ScratchpadPage draft={scratchDraft} onDraftChange={setScratchDraft}
                sending={scratchSending} onSendingChange={setScratchSending} hub={hub} devices={devices} directHost={directHost}
                refreshClipboardDevices={refreshClipboardDevices} onClipboardPendingChange={setClipboardPending}
                aiEnabled={Boolean(ai.settings?.enabled && ai.settings.configured)} />}
            </SectionBoundary>
          </motion.section>
        </main>
        </>}
        {player.origin && <SectionBoundary overlay onBack={finishPlayer}>
          <PlayerOverlay player={player} open={player.open && view === player.origin && !deckOpen
            && (!player.deviceId || Boolean(playerDevice?.snapshot)) && player.deviceId === (view === 'today' ? primaryId : controlId)}
            media={media} platform={platform} device={playerDevice}
            commandsReadAt={lastAgentRead.current?.data === agents.data ? lastAgentRead.current?.startedAt : undefined}
            reload={agents.retry} onClose={closePlayer} onExited={finishPlayer}
            lyricsPreferred={playerLyrics} onLyrics={setPlayerLyrics} />
        </SectionBoundary>}
        {deckOpen && <SectionBoundary fullViewport onBack={closeDeck}>
          <Suspense fallback={<p className="main-content" role="status">{t('正在加载 Deck…')}</p>}>
            <DeckPage hubOffline={telemetry.socketUnavailable} close={closeDeck} hub={hub} devices={devices} onTarget={setDeckDevice}
              defaultDevice={defaultDevice} sample={telemetry.sample} history={telemetry.history} focus={focusTimer} refreshDevices={agents.retry}
              calendar={calendarData} ambientMinutes={ambientMinutes} onAmbientMinutes={setAmbientMinutes} />
          </Suspense>
        </SectionBoundary>}
        <AnimatePresence>
          {jumpOpen && <SectionBoundary key="jump" overlay onBack={() => setJumpOpen(false)}>
            <QuickJump views={views} preferences={appearance.preferences} aiEnabled={ai.settings?.enabled}
              onClose={() => setJumpOpen(false)} onPick={jumpTo} />
          </SectionBoundary>}
          {layoutOpen && <SectionBoundary key="layout" overlay onBack={() => setLayoutOpen(false)}>
            <Modal id="edit-layout" className="layout-dialog" title={t('编辑布局')} onClose={() => setLayoutOpen(false)}>
              <OverviewSettings appearance={appearance} />
            </Modal>
          </SectionBoundary>}
          {chat && ai.settings?.enabled && <SectionBoundary key="chat" overlay onBack={() => setChat(false)}>
            <Suspense fallback={null}><AiChat settings={ai.settings} onClose={() => setChat(false)} /></Suspense>
          </SectionBoundary>}
          {settings && <SectionBoundary key="settings" overlay onBack={closeSettings}>
            <AppearanceDialog appearance={appearance} ai={ai} telemetry={telemetry}
              initialCategory={settingsCategory} onOpenWizard={() => setWizardOpen(true)} wizardOpen={wizardOpen}
              directHost={directHost} canRestart={canRestart}
              onPowerSlotsSaved={power.retry}
              deviceSettings={{ hub, devices, aliases, defaultDevice, error: agents.error || aliasResource.error,
                hubVersion: agents.data?.hub_version,
                loading: agents.data == null && !agents.error,
                onRename: renameDevice, onRemove: removeDevice,
                onDefault: (id) => { appearance.update('defaultDevice', id); chooseDevice(null); } }}
              onClose={closeSettings} />
          </SectionBoundary>}
          {wizardOpen && directHost && <SectionBoundary key="setup-wizard" overlay onBack={closeWizard}>
            <Suspense fallback={null}>
              <SetupWizard desktop={setupDesktop} canRestart={canRestart} onClose={closeWizard} onRemember={rememberSetupWizard} onOpenHost={() => {
                openSettings('host');
                closeWizard();
              }} />
            </Suspense>
          </SectionBoundary>}
          {monitorOpen && <SectionBoundary key="monitor" overlay onBack={() => setMonitorOpen(false)}>
            <MonitorPage telemetry={telemetry} dark={dark} power={power} hub={hub} refreshSignal={agents.data}
              onClose={() => setMonitorOpen(false)} devices={onlineDevices} device={device} onDevice={chooseDevice} />
          </SectionBoundary>}
          {clockOpen && <SectionBoundary key="clock" overlay onBack={() => setClockOpen(false)}>
            <ClockDialog calendar={calendarData} style={appearance.preferences.clockStyle} focus={focusTimer} onClose={() => setClockOpen(false)} />
          </SectionBoundary>}
        </AnimatePresence>
        <FocusNotice notice={focusTimer.notice} clockOpen={clockOpen} />
        {desktopPlatform && <DownloadToast />}
      </AppearanceFrame>
    </MotionConfig>
  );
}
