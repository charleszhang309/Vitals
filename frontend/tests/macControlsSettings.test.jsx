import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { JSDOM } from 'jsdom';
import { expect, it, vi } from 'vitest';

const startup = join(dirname(fileURLToPath(import.meta.url)), '../../desktop/startup');
const html = readFileSync(join(startup, 'settings.html'), 'utf8');
const script = readFileSync(join(startup, 'settings.js'), 'utf8');

it('sends only edited Mac settings and reloads a stale folder list', async () => {
  const dom = new JSDOM(html, { url: 'http://vitals.test/', runScripts: 'outside-only' });
  const { window } = dom;
  let saved = { revision: 'r1', dnd_shortcut: 'Old', folders: [
    { id: 'work', path: '/Volumes/Work', available: false },
  ] };
  const writes = [];
  window.__TAURI__ = { core: { async invoke(command, args) {
    if (command === 'read_desktop_settings') {
      return { role: 'remote', url: 'https://hub.test', mac_agent: { device_name: '', reminders_list: '' } };
    }
    if (command === 'read_mac_controls') return saved;
    if (command === 'mac_hub_folders') return [];
    if (command === 'save_mac_controls') {
      const { controls } = args;
      writes.push(controls);
      if (controls.folders) throw 'mac_controls_changed';
      saved = { ...saved, ...controls, revision: 'r2' };
      return saved;
    }
    return { allowed: false };
  } } };
  const get = (id) => window.document.getElementById(id);
  const save = () => get('mac-controls-save').click();
  const change = (input, value) => {
    input.value = value;
    input.dispatchEvent(new window.Event('input', { bubbles: true }));
  };
  try {
    window.eval(script);
    await vi.waitFor(() => expect(get('mac-folders').textContent).toContain('Folder unavailable'));
    change(get('mac-shortcut'), 'Focus');
    save();
    await vi.waitFor(() => expect(get('mac-controls-feedback').textContent).toBe('Saved'));
    expect(writes).toEqual([{ dnd_shortcut: 'Focus' }]);

    saved = { ...saved, revision: 'r3', folders: [...saved.folders, { id: 'new', path: '/New', available: true }] };
    get('mac-folders').querySelector('button').click();
    save();
    await vi.waitFor(() => expect(get('mac-controls-feedback').textContent).toMatch(/reloaded/));
    expect(writes[1]).toEqual({ folders: [], revision: 'r2' });
    expect([...get('mac-folders').querySelectorAll('input')].map(({ value }) => value)).toEqual([
      'work', '/Volumes/Work', 'new', '/New',
    ]);
    expect(get('mac-controls-save').disabled).toBe(true);
  } finally {
    window.close();
  }
});
