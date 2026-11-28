// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import App from '../src/App.jsx';
import { I18nProvider } from '../src/i18n/index.jsx';

vi.mock('../src/appearance.jsx', () => ({
  AppearanceFrame: ({ children }) => children,
  AppearanceDialog: () => null,
  useAppearance: () => ({ preferences: { defaultDevice: 'hub', widgets: {}, cardOrder: [], cardWidths: {} } }),
}));
vi.mock('../src/Clock.jsx', () => ({ HeaderClock: () => null, FocusNotice: () => null, ClockDialog: () => null }));
vi.mock('../src/useOverviewResource.js', () => ({ default: () => ({ data: null }) }));
vi.mock('../src/useTelemetry.js', () => ({ useTelemetry: () => ({}) }));
vi.mock('../src/useMedia.js', () => ({ useMedia: () => ({}) }));
vi.mock('../src/useFocusTimer.js', () => ({ useFocusTimer: () => ({}) }));
vi.mock('../src/useAiSettings.js', () => ({ useAiSettings: () => ({}) }));
vi.mock('../src/HostControls.jsx', () => ({ usePowerControls: () => ({}) }));
vi.mock('../src/TodayPage.jsx', () => ({ default: () => <h1>Today</h1> }));
vi.mock('../src/ControlPage.jsx', () => ({ default: () => null }));
vi.mock('../src/MonitorPage.jsx', () => ({ default: () => null }));
vi.mock('../src/ScratchpadPage.jsx', () => ({ default: () => <h1>Scratchpad</h1> }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it('mounts Scratchpad and scrolls the new tabpanel in the same act', () => {
  const panelsAtScroll = [];
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {
    panelsAtScroll.push(document.querySelector('[role="tabpanel"]')?.id);
  });
  render(<I18nProvider><App /></I18nProvider>);
  expect(screen.getByRole('tabpanel').id).toBe('panel-today');
  const tab = screen.getAllByRole('tab').find((element) => element.id === 'tab-scratchpad');
  act(() => tab.click());
  expect(screen.getByRole('tabpanel', { name: tab.textContent }).id).toBe('panel-scratchpad');
  expect(screen.getByRole('heading', { name: 'Scratchpad' })).toBeTruthy();
  expect(panelsAtScroll.at(-1)).toBe('panel-scratchpad');
});
