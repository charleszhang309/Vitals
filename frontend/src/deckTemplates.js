export const appKey = (id) => /\.exe$/i.test(id) ? id.toLowerCase() : id;

export function autoScene(previous, current, manual, paused, scenes) {
  if (previous === undefined || !current || manual || paused || appKey(previous) === appKey(current)) return null;
  return scenes.find((scene) => scene.auto_apps?.some((id) => appKey(id) === appKey(current)))?.id ?? null;
}

const tile = (id, params, icon, color, kind = 'action') => ({
  kind, icon, color, title: '', span: 1, steps: [{ action: { id, params }, delay_ms: 0 }],
});
const volume = (step) => tile('volume', { step }, step > 0 ? '+' : '−', 'blue');
const media = (action, icon) => tile('media', { action }, icon, 'purple', action === 'toggle' ? 'toggle' : 'action');
const play = media('toggle', '⏯');
const capture = tile('preset', { preset: 'region_screenshot' }, '▣', 'teal');
const mic = tile('mute', { direction: 'input' }, '🎙', 'pink', 'toggle');
const dnd = tile('dnd', { mode: 'toggle' }, '☾', 'purple', 'toggle');

export const templates = [
  { title: '写代码', icon: '⌨', color: 'teal', description: '专注计时、截图与音频控制',
    launch: [['code.exe', 'com.microsoft.VSCode'], ['windowsterminal.exe', 'com.apple.Terminal']],
    grid: '3x2', auto_apps: ['code.exe', 'com.microsoft.VSCode'],
    tiles: [tile('focus', { action: 'toggle' }, '⏱', 'teal', 'toggle'), capture, mic, volume(-10), volume(10), play] },
  { title: '开会', icon: '🎙', color: 'blue', description: '麦克风、扬声器与勿扰控制',
    grid: '3x2', auto_apps: ['zoom.exe', 'us.zoom.xos', 'ms-teams.exe', 'com.microsoft.teams2'],
    tiles: [mic, tile('mute', { direction: 'output' }, '🔈', 'blue', 'toggle'), dnd, volume(-10), volume(10), capture] },
  { title: '游戏', icon: '🎮', color: 'amber', description: '性能模式、游戏截图与媒体控制',
    grid: '3x2', auto_apps: ['steam.exe', 'com.valvesoftware.steam'],
    tiles: [tile('power', { mode: 'performance' }, '⚡', 'amber'), dnd, capture, volume(-10), volume(10), play] },
  { title: '看视频', icon: '▶', color: 'purple', description: '播放、音量与屏幕亮度',
    grid: '4x3', auto_apps: ['vlc.exe', 'org.videolan.vlc', 'com.apple.TV'],
    tiles: [media('previous', '⏮'), play, media('next', '⏭'), tile('appearance', { mode: 'toggle' }, '◐', 'purple', 'toggle'),
      volume(-10), volume(10), tile('brightness', { display: 'all', mode: 'step', value: 10 }, '☀', 'amber')] },
];

export function fromTemplate(template, id, scenes, installed = []) {
  const { description, launch = [], ...scene } = structuredClone(template);
  const used = new Set(scenes.flatMap((item) => item.auto_apps ?? []).map(appKey));
  const launchers = launch.flatMap((ids) => {
    const app = installed.find((item) => ids.includes(item.foreground_id));
    return app ? [{ ...tile('app', { app_id: app.id }, `app:${app.id}`, scene.color), title: app.name.slice(0, 40) }] : [];
  });
  if (launchers.length) {
    scene.grid = '4x3';
    scene.tiles.unshift(...launchers);
  }
  return { ...scene, id, folder: false, auto_apps: scene.auto_apps.filter((app) => !used.has(appKey(app))) };
}
