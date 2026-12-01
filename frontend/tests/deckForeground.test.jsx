import { describe, expect, it } from 'vitest';
import { actionGroups, palettes } from '../src/DeckEditor.jsx';
import { fitsDeckGrid, grids } from '../src/deckLayout.js';
import { autoScene, fromTemplate, templates } from '../src/deckTemplates.js';

const scenes = [{ id: 'work', auto_apps: ['code.exe', 'com.microsoft.VSCode'] }, { id: 'empty' }];

describe('foreground transitions', () => {
  it('treats the initial target reading as a baseline', () => {
    expect(autoScene(undefined, 'code.exe', false, false, scenes)).toBeNull();
    expect(autoScene(null, 'code.exe', false, false, scenes)).toBe('work');
  });
  it('leaves manual navigation alone until the next matching change', () => {
    expect(autoScene('code.exe', 'Code.EXE', true, false, scenes)).toBeNull();
    expect(autoScene('code.exe', 'Code.EXE', false, false, scenes)).toBeNull();
    expect(autoScene('code.exe', 'other.exe', false, false, scenes)).toBeNull();
    expect(autoScene('other.exe', 'CODE.EXE', false, false, scenes)).toBe('work');
  });
  it('consumes paused changes and preserves bundle ID case', () => {
    expect(autoScene('other', 'com.microsoft.VSCode', false, true, scenes)).toBeNull();
    expect(autoScene('com.microsoft.VSCode', 'com.microsoft.VSCode', false, false, scenes)).toBeNull();
    expect(autoScene('other', 'com.microsoft.vscode', false, false, scenes)).toBeNull();
    expect(autoScene('other', 'com.microsoft.VSCode', false, false, scenes)).toBe('work');
  });
});

describe('built-in scene templates', () => {
  const actions = new Set(actionGroups.flatMap(([, ids]) => ids));
  it.each(templates)('creates a valid, independent $title scene', (template) => {
    const scene = fromTemplate(template, 'unique', []);
    const [cols, rows] = grids[scene.grid];
    expect(scene.tiles.length).toBeLessThanOrEqual(cols * rows);
    expect(fitsDeckGrid(scene, scene.grid)).toBe(true);
    expect(palettes).toContain(scene.color);
    expect(scene.icon).toBeTruthy();
    expect(scene.tiles).not.toBe(template.tiles);
    for (const tile of scene.tiles) {
      expect(['action', 'toggle']).toContain(tile.kind);
      expect(palettes).toContain(tile.color);
      expect(tile.steps.length).toBeGreaterThan(0);
      for (const step of tile.steps) expect(actions.has(step.action.id)).toBe(true);
    }
  });
  it('omits identities claimed by other scenes', () => {
    const existing = [{ auto_apps: ['CODE.EXE'] }];
    expect(fromTemplate(templates[0], 'copy', existing).auto_apps).toEqual(['com.microsoft.VSCode']);
    expect(templates[0].auto_apps).toContain('code.exe');
  });

  it('binds optional launch tiles to real launcher IDs on the target', () => {
    const apps = [{ id: '12345678', foreground_id: 'code.exe', name: 'Visual Studio Code' }];
    const scene = fromTemplate(templates[0], 'work', [], apps);
    expect(scene.tiles[0].steps[0].action).toEqual({ id: 'app', params: { app_id: '12345678' } });
    expect(fitsDeckGrid(scene)).toBe(true);
  });
});
