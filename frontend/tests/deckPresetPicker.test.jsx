import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { TileEditor } from '../src/DeckEditor.jsx';
import { setLocale } from '../src/i18n/messages.js';

const presetField = { id: 'preset', name: '预设', type: 'select', options: [
  { value: 'show_desktop', label: '显示桌面', platforms: ['windows', 'macos'] },
  { value: 'mission_control', label: '调度中心', platforms: ['windows', 'macos'] },
  { value: 'desktop_left', label: '左侧桌面', platforms: ['windows', 'macos'],
    shortcuts: { windows: 'ctrl+win+left', macos: 'ctrl+left' } },
  { value: 'task_manager', label: '任务管理器', platforms: ['windows'] },
  { value: 'spotlight', label: '聚焦搜索', platforms: ['macos'] },
] };
const catalog = { actions: [{ id: 'preset', name: '桌面预设', parameters: [presetField] }], plugins: [], launchers: [], webhooks: [] };
const scene = { id: 'main', title: 'Main', grid: '3x2', tiles: [] };
const tile = (preset) => ({ kind: 'action', title: '', icon: '', color: 'slate', span: 1,
  steps: [{ action: { id: 'preset', params: { preset } }, delay_ms: 0 }] });

function presetSelect(platform, preset, set = vi.fn()) {
  setLocale('en-US');
  render(<TileEditor tile={tile(preset)} set={set} scene={scene} scenes={[scene]} catalog={catalog}
    platform={platform} canExpand={false} onClose={() => {}} onRemove={() => {}} ensureFolder={() => {}} />);
  return screen.getAllByRole('combobox').find((element) => [...element.querySelectorAll('optgroup')].some((group) => group.label === 'macOS'));
}

describe('Deck preset picker', () => {
  it('labels each option with that OS shortcut', () => {
    const select = presetSelect('macos', 'desktop_left');
    const labels = [...select.querySelectorAll('optgroup')].map((group) =>
      [...group.querySelectorAll('option')].find((option) => option.textContent.startsWith('Desktop Left'))?.textContent);
    expect(labels).toEqual([expect.stringMatching(/ · ⌃←$/), expect.stringMatching(/ · Ctrl\+Win\+←$/)]);
  });

  it('shows a shared preset in the target OS group, listed first', () => {
    const select = presetSelect('macos', 'show_desktop');
    const groups = [...select.querySelectorAll('optgroup')].map((group) => group.label);
    expect(groups).toEqual(['macOS', 'Windows']);
    expect(select.selectedOptions[0].parentElement.label).toBe('macOS');
    expect(select.selectedOptions[0].textContent).toBe('Show Desktop');
  });

  it('keeps every option value unique and saves the preset id', () => {
    const set = vi.fn();
    const select = presetSelect('windows', 'mission_control', set);
    const values = [...select.querySelectorAll('option')].map((option) => option.value);
    expect(new Set(values).size).toBe(values.length);
    expect(select.selectedOptions[0].parentElement.label).toBe('Windows');
    const spotlight = [...select.querySelectorAll('option')].find((option) => option.value.startsWith('macos:')
      && option.textContent === 'Spotlight');
    fireEvent.change(select, { target: { value: spotlight.value } });
    expect(set.mock.calls.at(-1)[0].steps[0].action.params.preset).toBe('spotlight');
  });
});
