import { createElement } from 'react';
import {
  Activity, AppWindow, ArrowDownUp, AudioLines, BatteryCharging, BellOff, Gamepad2, Mouse, Pin, SunMoon, Bell, Bookmark, Bot, Camera, Circle, Clapperboard, ClipboardPaste, Code2, Coffee, Cpu,
  ExternalLink, Film, Gpu, MemoryStick, Flame, FolderOpen, Gauge, Globe, Headphones, Home, Keyboard, Layers, Lock, Mic, MicOff,
  Monitor, MonitorOff, MonitorSpeaker, Moon, Music, Pause, Play, Plug, Power, Radio, Rocket, Scissors, Search,
  SkipBack, SkipForward, Sliders, Sparkles, Sun, Terminal, Thermometer, Timer, Tv, Video, Volume1, Volume2,
  VolumeX, Wifi, Zap,
} from 'lucide-react';

/*
 * Deck icons are drawn for 60–120px keycaps, not 16px toolbars: two-tone shapes
 * (a faint filled plane plus a bold stroke) read as "printed under the acrylic".
 */
function customIcon(nodes) {
  return function CustomDeckIcon({ size = 24, strokeWidth = 1.8, ...props }) {
    return createElement(
      'svg',
      {
        xmlns: 'http://www.w3.org/2000/svg',
        width: size,
        height: size,
        viewBox: '0 0 24 24',
        fill: 'none',
        stroke: 'currentColor',
        strokeWidth,
        strokeLinecap: 'round',
        strokeLinejoin: 'round',
        'aria-hidden': 'true',
        ...props,
      },
      ...nodes.map(([tag, attrs], index) => createElement(tag, { key: index, ...attrs })),
    );
  };
}

const plane = { fill: 'currentColor', opacity: 0.18, stroke: 'none' };
const solid = { fill: 'currentColor', stroke: 'none' };
const screen = ['rect', { x: 2.5, y: 3.5, width: 19, height: 13.5, rx: 2.6 }];
const screenFill = ['rect', { x: 2.5, y: 3.5, width: 19, height: 13.5, rx: 2.6, ...plane }];
const stand = ['path', { d: 'M8.5 21h7M12 17v4' }];
const frame = ['rect', { x: 2.5, y: 4, width: 19, height: 16, rx: 2.8 }];

const ObsIcon = customIcon([
  ['circle', { cx: 12, cy: 12, r: 9 }],
  ['circle', { cx: 12, cy: 12, r: 5, fill: 'currentColor', opacity: 0.24 }],
  ['path', { d: 'M12 7v10M7 12h10' }],
]);

const DavinciIcon = customIcon([
  ['circle', { cx: 12, cy: 12, r: 8, opacity: 0.22, fill: 'currentColor' }],
  ['path', { d: 'M12 4v16M4 12h16' }],
  ['circle', { cx: 12, cy: 12, r: 3 }],
]);

const RecIcon = customIcon([
  ['circle', { cx: 12, cy: 12, r: 8, fill: 'currentColor', opacity: 0.85 }],
  ['circle', { cx: 12, cy: 12, r: 8 }],
]);

const ScreenPeekIcon = customIcon([
  screenFill, screen, stand,
  ['path', { d: 'M6.2 10.25S8.2 7 12 7s5.8 3.25 5.8 3.25S15.8 13.5 12 13.5s-5.8-3.25-5.8-3.25Z' }],
  ['circle', { cx: 12, cy: 10.25, r: 1.7, ...solid }],
]);

const StreamIcon = customIcon([
  ['path', { d: 'M5 12.55a11 11 0 0 1 14.08 0' }],
  ['path', { d: 'M1.42 9a16 16 0 0 1 21.16 0' }],
  ['path', { d: 'M8.53 16.11a6 6 0 0 1 6.95 0' }],
  ['circle', { cx: 12, cy: 20, r: 1, fill: 'currentColor' }],
]);

const SceneIcon = customIcon([
  ['rect', { x: 2, y: 3, width: 20, height: 14, rx: 2 }],
  ['path', { d: 'M8 21h8M12 17v4' }],
  ['rect', { x: 6, y: 7, width: 5, height: 6, rx: 1, fill: 'currentColor', opacity: 0.2 }],
  ['rect', { x: 13, y: 7, width: 5, height: 6, rx: 1, fill: 'currentColor', opacity: 0.2 }],
]);

const DesktopLeftIcon = customIcon([
  screenFill, screen, stand,
  ['path', { d: 'M15.5 10.25h-7M11.25 7.25l-3 3 3 3' }],
]);

const DesktopRightIcon = customIcon([
  screenFill, screen, stand,
  ['path', { d: 'M8.5 10.25h7M12.75 7.25l3 3-3 3' }],
]);

const DisplayOffIcon = customIcon([
  screenFill, screen, stand,
  ['path', { d: 'M12 6.5v3.5' }],
  ['path', { d: 'M9.3 8.1a3.9 3.9 0 1 0 5.4 0' }],
]);

const SnapLeftIcon = customIcon([
  frame,
  ['rect', { x: 5, y: 6.5, width: 6.5, height: 11, rx: 1.3, fill: 'currentColor', opacity: 0.55, stroke: 'none' }],
  ['path', { d: 'M14.5 12h3.5' }],
]);

const SnapRightIcon = customIcon([
  frame,
  ['rect', { x: 12.5, y: 6.5, width: 6.5, height: 11, rx: 1.3, fill: 'currentColor', opacity: 0.55, stroke: 'none' }],
  ['path', { d: 'M6 12h3.5' }],
]);

const MaximizeWindowIcon = customIcon([
  frame,
  ['path', { d: 'M2.5 8.5h19' }],
  ['rect', { x: 5, y: 11, width: 14, height: 6.5, rx: 1.2, ...plane }],
  ['path', { d: 'M9 14.25h6M12 11.75v5' }],
]);

const TaskViewIcon = customIcon([
  ['rect', { x: 2.5, y: 5, width: 8.5, height: 6.5, rx: 1.6, ...plane }],
  ['rect', { x: 2.5, y: 5, width: 8.5, height: 6.5, rx: 1.6 }],
  ['rect', { x: 13, y: 5, width: 8.5, height: 6.5, rx: 1.6 }],
  ['rect', { x: 2.5, y: 13.5, width: 8.5, height: 6.5, rx: 1.6 }],
  ['rect', { x: 13, y: 13.5, width: 8.5, height: 6.5, rx: 1.6, ...plane }],
  ['rect', { x: 13, y: 13.5, width: 8.5, height: 6.5, rx: 1.6 }],
]);

const MissionControlIcon = customIcon([
  frame,
  ['rect', { x: 5.5, y: 7, width: 5.5, height: 4, rx: 1, ...plane }],
  ['rect', { x: 13, y: 7, width: 5.5, height: 4, rx: 1 }],
  ['rect', { x: 5.5, y: 13, width: 5.5, height: 4, rx: 1 }],
  ['rect', { x: 13, y: 13, width: 5.5, height: 4, rx: 1, ...plane }],
]);

const NewDesktopIcon = customIcon([screenFill, screen, stand, ['path', { d: 'M12 7v6.5M8.75 10.25h6.5' }]]);
const CloseDesktopIcon = customIcon([screenFill, screen, stand, ['path', { d: 'm9.5 7.75 5 5M14.5 7.75l-5 5' }]]);

const SwitchAppIcon = customIcon([
  ['rect', { x: 2.5, y: 6, width: 8.5, height: 8.5, rx: 2.2, ...plane }],
  ['rect', { x: 2.5, y: 6, width: 8.5, height: 8.5, rx: 2.2 }],
  ['rect', { x: 13, y: 9.5, width: 8.5, height: 8.5, rx: 2.2 }],
  ['path', { d: 'M13 4.5h3.5a2 2 0 0 1 2 2V7M8 19.5H7.5a2 2 0 0 1-2-2V17' }],
]);

const ShowDesktopIcon = customIcon([
  screenFill, screen, stand,
  ['path', { d: 'M7 13.5h10' }],
  ['path', { d: 'M12 6.5v4.5M9.75 8.75 12 11l2.25-2.25' }],
]);

const SnipIcon = customIcon([
  ['path', { d: 'M3 8V5.5A2.5 2.5 0 0 1 5.5 3H8M16 3h2.5A2.5 2.5 0 0 1 21 5.5V8M21 16v2.5a2.5 2.5 0 0 1-2.5 2.5H16M8 21H5.5A2.5 2.5 0 0 1 3 18.5V16' }],
  ['rect', { x: 7, y: 7, width: 10, height: 10, rx: 1.6, ...plane }],
  ['path', { d: 'M12 9v6M9 12h6' }],
]);

const OpenUrlIcon = customIcon([
  ['circle', { cx: 11, cy: 13, r: 8, ...plane }],
  ['circle', { cx: 11, cy: 13, r: 8 }],
  ['path', { d: 'M3 13h16M11 5c2.2 2.2 3.2 5 3.2 8s-1 5.8-3.2 8c-2.2-2.2-3.2-5-3.2-8s1-5.8 3.2-8' }],
  ['path', { d: 'M16 2.5h5.5V8M21.5 2.5l-5 5' }],
]);

const LaunchAppIcon = customIcon([
  ['rect', { x: 3, y: 3, width: 7.5, height: 7.5, rx: 2.2, ...plane }],
  ['rect', { x: 3, y: 3, width: 7.5, height: 7.5, rx: 2.2 }],
  ['rect', { x: 13.5, y: 3, width: 7.5, height: 7.5, rx: 2.2 }],
  ['rect', { x: 3, y: 13.5, width: 7.5, height: 7.5, rx: 2.2 }],
  ['path', { d: 'M17.25 14v6.5M14 17.25h6.5' }],
]);

const SystemIcon = customIcon([
  ['rect', { x: 2.5, y: 3, width: 19, height: 18, rx: 3, ...plane }],
  ['rect', { x: 2.5, y: 3, width: 19, height: 18, rx: 3 }],
  ['path', { d: 'M6 15.5l3-3.5 2.75 2.5L15 9l3 3.5' }],
]);

const speaker = 'M11 4.7a.7.7 0 0 0-1.2-.5L6.4 7.6a1.4 1.4 0 0 1-1 .4H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.4a1.4 1.4 0 0 1 1 .4l3.4 3.4a.7.7 0 0 0 1.2-.5Z';
const VolumeDownIcon = customIcon([['path', { d: speaker, ...plane }], ['path', { d: speaker }], ['path', { d: 'M15 12h6' }]]);
const VolumeUpIcon = customIcon([['path', { d: speaker, ...plane }], ['path', { d: speaker }], ['path', { d: 'M15 12h6M18 9v6' }]]);

export const DECK_ICONS = {
  'volume-2': Volume2, 'volume-1': Volume1, 'volume-x': VolumeX,
  mic: Mic, 'mic-off': MicOff, headphones: Headphones,
  play: Play, pause: Pause, 'skip-back': SkipBack, 'skip-forward': SkipForward, music: Music,
  video: Video, radio: Radio, clapperboard: Clapperboard, film: Film, scissors: Scissors, camera: Camera, tv: Tv,
  monitor: Monitor, 'monitor-off': MonitorOff, lock: Lock, power: Power, moon: Moon, sun: Sun,
  keyboard: Keyboard, terminal: Terminal, 'code-2': Code2, rocket: Rocket, globe: Globe,
  layers: Layers, sliders: Sliders, timer: Timer, thermometer: Thermometer, cpu: Cpu,
  sparkles: Sparkles, bot: Bot, 'folder-open': FolderOpen, plug: Plug, zap: Zap, flame: Flame,
  bell: Bell, bookmark: Bookmark, wifi: Wifi, home: Home, circle: Circle,
  search: Search, activity: Activity, pin: Pin, 'bell-off': BellOff, 'sun-moon': SunMoon, mouse: Mouse,
  gamepad: Gamepad2, battery: BatteryCharging, 'arrow-down-up': ArrowDownUp, 'audio-lines': AudioLines, coffee: Coffee, clipboard: ClipboardPaste, gauge: Gauge,
  'external-link': ExternalLink, 'app-window': AppWindow, 'audio-output': MonitorSpeaker,
  obs: ObsIcon, davinci: DavinciIcon, rec: RecIcon,
  'screen-peek': ScreenPeekIcon, stream: StreamIcon, scene: SceneIcon,
  'desktop-left': DesktopLeftIcon, 'desktop-right': DesktopRightIcon, 'display-off': DisplayOffIcon,
  'snap-left': SnapLeftIcon, 'snap-right': SnapRightIcon, 'maximize-window': MaximizeWindowIcon,
  'task-view': TaskViewIcon, 'mission-control': MissionControlIcon, 'new-desktop': NewDesktopIcon,
  'close-desktop': CloseDesktopIcon, 'switch-app': SwitchAppIcon, 'show-desktop': ShowDesktopIcon,
  snip: SnipIcon, 'volume-down': VolumeDownIcon, 'volume-up': VolumeUpIcon, gpu: Gpu, memory: MemoryStick, 'open-url': OpenUrlIcon, 'launch-app': LaunchAppIcon, system: SystemIcon,
};

/** Icon shown for each desktop preset; unknown presets fall back to a keyboard. */
export const PRESET_ICONS = {
  desktop_left: 'desktop-left', desktop_right: 'desktop-right', snap_left: 'snap-left', snap_right: 'snap-right',
  new_desktop: 'new-desktop', close_desktop: 'close-desktop', task_view: 'task-view',
  mission_control: 'mission-control', switch_app: 'switch-app',
  task_manager: 'activity', snipping_tool: 'snip', show_desktop: 'show-desktop', maximize_window: 'maximize-window',
  spotlight: 'search', screenshot_area: 'snip', region_screenshot: 'snip', lock_screen: 'lock', mac_show_desktop: 'show-desktop',
};

export const DECK_ICON_KEYS = Object.keys(DECK_ICONS);
export const CUSTOM_ICON_RE = /^\/api\/deck\/icons\/[a-f0-9]{64}\.(?:png|jpg|webp|svg)$/;
