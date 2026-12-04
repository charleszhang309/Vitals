const form = document.querySelector('form');
const remote = document.getElementById('remote');
const description = document.getElementById('description');
const feedback = document.getElementById('feedback');
const url = document.getElementById('url');
const token = document.getElementById('token');
const save = form.querySelector('button');
let storedUrl = '';
const chinese = new URLSearchParams(location.search).get('language') === 'zh-CN';
document.documentElement.lang = chinese ? 'zh-CN' : 'en';
if (chinese) {
  document.title = 'Vitals 桌面设置';
  const labels = {
    heading: '桌面模式',
    'role-legend': '选择运行方式',
    'hub-label': '主机（Hub）',
    'remote-label': '远程（Remote）',
    'url-label': '主机 HTTPS 地址',
    'token-label': '配对令牌',
    save: '保存并应用',
  };
  for (const [id, label] of Object.entries(labels)) {
    document.getElementById(id).textContent = label;
  }
  remote.setAttribute('aria-label', '远程主机连接');
  const keyboardLabels = {
    'keyboard-heading': 'Deck 键盘控制',
    'kb-regrant-title': 'Vitals 已更新，需要在 macOS 中重新授权',
    'kb-regrant-1': '打开「系统设置」，进入「隐私与安全性」。',
    'kb-regrant-2': '在「录屏与系统录音」和「System & App Protection Override」中选中 Vitals，点「−」删除。',
    'kb-regrant-3': '点「+」重新添加「应用程序」中的 Vitals 并打开，然后退出并重新打开 Vitals。',
    'keyboard-summary': '允许主机上的 Vitals Deck 在这台 Mac 上按键：Spotlight、显示桌面、自定义快捷键和文本。',
    'kb-switch-label': '这台 Mac',
    'kb-permission-label': 'macOS 权限',
    'kb-warning-title': '开启前请阅读',
    'kb-risk-grant': '在 macOS 27.3 上，这项权限属于「System & App Protection Override」。完整授权允许 Vitals 读取、修改和导出你的全部数据，以你的身份浏览网页，看到你输入的所有内容，并控制这台 Mac。',
    'kb-risk-remote': 'Vitals 会执行主机发来的按键。如果你网络中的某台设备被入侵，它可能借此控制这台 Mac。',
    'kb-risk-network': '请只使用 Tailscale Serve，不要开启 Funnel；将 Tailscale 访问限制在你自己的设备，并且不要分享配对令牌。',
    'kb-consent-label': '我了解以上风险，并决定开启',
    'kb-step-1': '在「系统设置 → 隐私与安全性」中打开「System & App Protection Override」（面板显示英文）。',
    'kb-step-2': '添加或选中 Vitals，逐项确认后选择「Allow」。',
    'kb-step-3': '回到这个窗口，状态会自动更新。',
    'kb-revoke': '如需撤销，请关闭此开关，并从「系统设置 → 隐私与安全性 → System & App Protection Override」移除 Vitals。每次按键都会记录在 ~/Library/Logs/vitals-input.log（文本只记录长度）。',
  };
  Object.assign(keyboardLabels, {
    'screen-heading': '屏幕录制',
    'screen-summary': '允许主机上的「看一眼屏幕」截取这台 Mac 的画面。',
    'sc-permission-label': 'macOS 权限',
    'sc-step-1': '点击下方的「打开录屏设置」。',
    'sc-step-2': '在「系统设置 → 隐私与安全性 → 录屏与系统录音」中打开 Vitals。',
    'sc-step-3': '从菜单栏退出 Vitals，再重新打开。',
    'sc-request': '打开录屏设置',
  });
  for (const [id, label] of Object.entries(keyboardLabels)) {
    document.getElementById(id).textContent = label;
  }
}

const messages = chinese ? {
  hub: '在本机运行 Vitals 服务并保存数据。',
  remote: '打开主机上的完整 Vitals 网页。macOS 同时运行本机设备代理。',
  saved: '已保存，留空可继续使用',
  needsConfiguration: '请重新选择并保存桌面模式。',
  readError: '无法读取桌面设置，请重新打开此窗口。',
  saveError: '无法保存桌面设置。',
} : {
  hub: 'Run the Vitals service and keep data on this computer.',
  remote: 'Open the full Vitals dashboard from the hub. On macOS, the Mac agent also runs locally.',
  saved: 'Saved. Leave blank to keep it.',
  needsConfiguration: 'Choose your desktop mode again and save it.',
  readError: 'Could not read desktop settings. Reopen this window and try again.',
  saveError: 'Could not save desktop settings.',
};

function update() {
  const useRemote = form.elements.role.value === 'remote';
  remote.hidden = remote.disabled = !useRemote;
  description.textContent = useRemote ? messages.remote : messages.hub;
  let sameServer = false;
  try {
    sameServer = Boolean(storedUrl) && new URL(url.value).href === storedUrl;
  } catch {
    // An incomplete address cannot use the saved token.
  }
  token.required = useRemote && !sameServer;
  token.placeholder = sameServer ? messages.saved : '';
}

form.addEventListener('input', update);
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  feedback.textContent = '';
  save.disabled = true;
  try {
    await window.__TAURI__.core.invoke('save_desktop_settings', {
      role: form.elements.role.value,
      url: url.value,
      token: token.value,
    });
    token.value = '';
  } catch (error) {
    feedback.textContent = typeof error === 'string' ? error : messages.saveError;
  } finally {
    save.disabled = false;
  }
});

async function load() {
  try {
    const settings = await window.__TAURI__.core.invoke('read_desktop_settings');
    form.elements.role.value = settings.role ?? 'hub';
    url.value = settings.url;
    storedUrl = settings.has_token ? settings.url : '';
    if (settings.mac_agent) setupMacPreferences(settings.mac_agent);
    if (!settings.role) feedback.textContent = messages.needsConfiguration;
    update();
    save.disabled = false;
  } catch {
    feedback.textContent = messages.readError;
  }
}

load();

const macEnglish = {
  'Mac 代理': 'Mac agent', '设备名称': 'Device name', '提醒事项列表': 'Reminders list',
  '列表留空时使用系统默认列表。名称留空时使用这台 Mac 的名称。': 'Leave the list blank to use the system default. Leave the device name blank to use this Mac’s name.',
  'Mac 控制': 'Mac controls', '勿扰快捷指令名称': 'Do Not Disturb shortcut name', 'Deck 自定义文件夹': 'Deck custom folders',
  '用于远程操作的文件夹 ID 必须与主机 Deck 中的文件夹 ID 一致。': 'Folder IDs used for remote actions must match the hub’s Deck folder IDs.',
  '添加文件夹': 'Add folder', '文件夹 ID': 'Folder ID', '绝对文件夹路径': 'Absolute folder path',
  '从主机选择文件夹 ID': 'Choose a hub folder ID', '删除': 'Delete', '保存': 'Save', '已保存': 'Saved',
  '无法保存 Mac 代理设置。': 'Could not save Mac agent settings.',
  '无法读取或保存 Mac 控制设置。': 'Could not read or save Mac controls.',
  '请填写有效的快捷指令名称、唯一的文件夹 ID 和绝对路径。': 'Enter a valid shortcut name, unique folder IDs, and absolute paths.',
  '文件夹不可用': 'Folder unavailable',
  '其他设备已修改，已重新载入': 'Settings changed on another device and have been reloaded.',
};
const t = (key) => chinese ? key : macEnglish[key];

function setupMacPreferences(initialAgent) {
  const labels = {
    'mac-agent-heading': t('Mac 代理'), 'mac-name-label': t('设备名称'), 'mac-reminders-label': t('提醒事项列表'),
    'mac-reminders-hint': t('列表留空时使用系统默认列表。名称留空时使用这台 Mac 的名称。'),
    'mac-agent-save': t('保存'), 'mac-controls-heading': t('Mac 控制'), 'mac-shortcut-label': t('勿扰快捷指令名称'),
    'mac-folders-label': t('Deck 自定义文件夹'), 'mac-folders-hint': t('用于远程操作的文件夹 ID 必须与主机 Deck 中的文件夹 ID 一致。'),
    'mac-add-folder': t('添加文件夹'), 'mac-controls-save': t('保存'),
  };
  const element = (id) => document.getElementById(id);
  for (const [id, label] of Object.entries(labels)) element(id).textContent = label;
  const invoke = window.__TAURI__.core.invoke;
  const agentForm = element('mac-agent-form');
  const deviceName = element('mac-device-name');
  const reminders = element('mac-reminders-list');
  let savedAgent = initialAgent;
  const agentDraft = () => ({ device_name: deviceName.value.trim(), reminders_list: reminders.value.trim() });
  const showAgent = () => {
    deviceName.value = savedAgent.device_name;
    reminders.value = savedAgent.reminders_list;
  };
  showAgent();
  bindForm(agentForm, 'mac-agent', agentDraft, () => savedAgent, async (preferences) => {
    savedAgent = await invoke('save_mac_agent_preferences', { preferences });
    showAgent();
  }, (error) => typeof error === 'string' ? error : t('无法保存 Mac 代理设置。'));
  element('mac-agent').hidden = false;

  const controlsForm = element('mac-controls-form');
  const fields = element('mac-controls-fields');
  const shortcut = element('mac-shortcut');
  const list = element('mac-folders');
  const add = element('mac-add-folder');
  let savedControls;
  let controlsBaseline;
  let folders = [];
  let choices = [];
  const controlsDraft = () => ({ dnd_shortcut: shortcut.value.trim(),
    folders: folders.map(({ id, path }) => ({ id: id.trim(), path: path.trim() })) });
  const controlsError = (error) => t({
    mac_controls_invalid: '请填写有效的快捷指令名称、唯一的文件夹 ID 和绝对路径。',
    mac_controls_folder_unavailable: '文件夹不可用',
    mac_controls_changed: '其他设备已修改，已重新载入',
  }[error] ?? '无法读取或保存 Mac 控制设置。');

  function bindForm(form, id, draft, baseline, submit, describeError) {
    const save = element(`${id}-save`);
    const fields = element(`${id}-fields`);
    const feedback = element(`${id}-feedback`);
    const update = () => { save.disabled = fields.disabled || JSON.stringify(draft()) === JSON.stringify(baseline()); };
    form.addEventListener('input', () => { feedback.textContent = ''; update(); });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (save.disabled) return;
      const values = draft();
      fields.disabled = true;
      update();
      try { await submit(values); feedback.textContent = t('已保存'); }
      catch (error) { feedback.textContent = describeError(error); }
      finally { fields.disabled = false; update(); }
    });
    update();
    return update;
  }

  function renderFolders() {
    list.replaceChildren(...folders.map((folder) => {
      const row = document.createElement('div');
      row.className = 'mac-folder';
      function input(key, label, maxLength) {
        const wrapper = document.createElement('label');
        const field = document.createElement('input');
        Object.assign(field, { value: folder[key], required: true, maxLength, spellcheck: false });
        field.addEventListener('input', () => { folder[key] = field.value; });
        wrapper.append(label, field);
        row.append(wrapper);
        return field;
      }
      const id = input('id', t('文件夹 ID'), 48);
      if (choices.length) {
        const picker = document.createElement('select');
        picker.setAttribute('aria-label', t('从主机选择文件夹 ID'));
        picker.append(new Option(t('从主机选择文件夹 ID'), ''),
          ...choices.map(({ id, name }) => new Option(`${name} · ${id}`, id)));
        picker.addEventListener('change', () => {
          if (picker.value) id.value = folder.id = picker.value;
          picker.value = '';
          updateControls();
        });
        row.append(picker);
      }
      const pathField = input('path', t('绝对文件夹路径'), 1024);
      const saved = savedControls.folders.find(({ id }) => id === folder.id);
      if (saved?.available === false) {
        const warning = document.createElement('small');
        warning.textContent = t('文件夹不可用');
        const updateWarning = () => { warning.hidden = folder.path.trim() !== saved.path || folder.id.trim() !== saved.id; };
        row.addEventListener('input', updateWarning);
        row.addEventListener('change', updateWarning);
        updateWarning();
        pathField.parentElement.append(warning);
      }
      const remove = document.createElement('button');
      Object.assign(remove, { type: 'button', className: 'secondary', textContent: t('删除') });
      remove.addEventListener('click', () => {
        folders = folders.filter((item) => item !== folder);
        renderFolders();
        updateControls();
      });
      row.append(remove);
      return row;
    }));
    add.disabled = folders.length >= 64;
  }
  function showControls() {
    shortcut.value = savedControls.dnd_shortcut;
    folders = savedControls.folders.map((folder) => ({ ...folder }));
    controlsBaseline = controlsDraft();
    renderFolders();
  }
  const updateControls = bindForm(controlsForm, 'mac-controls', controlsDraft, () => controlsBaseline, async (draft) => {
    const controls = Object.fromEntries(Object.entries(draft).filter(([key, value]) =>
      JSON.stringify(value) !== JSON.stringify(controlsBaseline[key])));
    if ('folders' in controls) controls.revision = savedControls.revision;
    try {
      savedControls = await invoke('save_mac_controls', { controls });
    } catch (error) {
      if (error === 'mac_controls_changed') {
        savedControls = await invoke('read_mac_controls');
        showControls();
      }
      throw error;
    }
    showControls();
  }, controlsError);
  fields.disabled = true;
  updateControls();
  add.addEventListener('click', () => {
    if (folders.length >= 64) return;
    folders.push({ id: '', path: '' });
    renderFolders();
    updateControls();
    list.lastElementChild?.querySelector('input')?.focus();
  });
  element('mac-controls').hidden = false;
  invoke('read_mac_controls').then((controls) => {
    savedControls = controls;
    showControls();
    fields.disabled = false;
    updateControls();
    return invoke('mac_hub_folders');
  }).then((items) => {
    choices = items;
    // A person may already be typing when the one-time catalog fetch finishes.
    if (choices.length && !list.contains(document.activeElement)) renderFolders();
  }).catch((error) => {
    if (!savedControls) element('mac-controls-feedback').textContent = controlsError(error);
  });
}

let permissionQueue = Promise.resolve();

function runPermissionOperation(operation) {
  const result = permissionQueue.then(operation);
  permissionQueue = result.catch(() => {});
  return result;
}

function throttlePermissionStatus(loadStatus) {
  let nextStart = 0;
  let pending = false;
  return function refresh() {
    if (pending) return;
    pending = true;
    setTimeout(() => {
      runPermissionOperation(async () => {
        nextStart = performance.now() + 5000;
        try {
          await loadStatus();
        } finally {
          pending = false;
        }
      });
    }, Math.max(0, nextStart - performance.now()));
  };
}

const keyboard = {
  section: document.getElementById('keyboard'),
  switchState: document.getElementById('kb-switch'),
  permission: document.getElementById('kb-permission'),
  warning: document.getElementById('kb-warning'),
  regrant: document.getElementById('kb-regrant'),
  consent: document.getElementById('kb-consent'),
  steps: document.getElementById('kb-steps'),
  feedback: document.getElementById('kb-feedback'),
  toggle: document.getElementById('kb-toggle'),
  revoke: document.getElementById('kb-revoke'),
};
const keyboardText = chinese ? {
  on: '已开启', off: '已关闭', allowed: '已允许', denied: '未允许',
  turnOn: '开启键盘控制', turnOff: '关闭键盘控制', error: '无法保存键盘控制设置。',
} : {
  on: 'On', off: 'Off', allowed: 'Allowed', denied: 'Not allowed',
  turnOn: 'Turn on keyboard control', turnOff: 'Turn off keyboard control', error: 'Could not save keyboard control.',
};
let keyboardStatus = null;
let keyboardBusy = false;

function renderKeyboard() {
  if (!keyboardStatus) return;
  const { enabled, post_event: allowed } = keyboardStatus;
  const reveal = keyboard.section.hidden;
  keyboard.section.hidden = false;
  keyboard.switchState.textContent = enabled ? keyboardText.on : keyboardText.off;
  keyboard.switchState.dataset.state = enabled ? 'on' : 'off';
  keyboard.permission.textContent = allowed ? keyboardText.allowed : keyboardText.denied;
  keyboard.permission.dataset.state = allowed ? 'on' : 'off';
  // While off, the risk warning and consent gate the switch; once on, only setup and revoke guidance remain.
  keyboard.regrant.hidden = keyboardStatus.regrant_hint !== true;
  keyboard.warning.hidden = enabled;
  // Keep the action next to what it depends on: under the consent box while off, under the status once on.
  if (enabled) keyboard.section.insertBefore(keyboard.toggle, keyboard.revoke);
  else keyboard.warning.append(keyboard.toggle);
  keyboard.toggle.before(keyboard.feedback);
  keyboard.steps.hidden = !enabled || allowed;
  keyboard.toggle.textContent = enabled ? keyboardText.turnOff : keyboardText.turnOn;
  keyboard.toggle.classList.toggle('secondary', enabled);
  keyboard.toggle.disabled = keyboardBusy || (!enabled && !keyboard.consent.checked);
  if (reveal && location.hash === '#keyboard') keyboard.section.scrollIntoView();
}

const loadKeyboard = throttlePermissionStatus(async () => {
  try {
    keyboardStatus = await window.__TAURI__.core.invoke('keyboard_control_status');
    renderKeyboard();
  } catch {
    // Only macOS builds with keyboard control expose this command.
  }
});

keyboard.consent.addEventListener('change', renderKeyboard);
keyboard.toggle.addEventListener('click', async () => {
  if (!keyboardStatus) return;
  const enabled = !keyboardStatus.enabled;
  if (enabled && !keyboard.consent.checked) return;
  keyboardBusy = true;
  keyboard.feedback.textContent = '';
  renderKeyboard();
  try {
    keyboardStatus = await runPermissionOperation(() =>
      window.__TAURI__.core.invoke('set_keyboard_control', { enabled }));
    if (!keyboardStatus.enabled) keyboard.consent.checked = false;
  } catch (error) {
    keyboard.feedback.textContent = typeof error === 'string' ? error : keyboardText.error;
  } finally {
    keyboardBusy = false;
    renderKeyboard();
  }
});
window.addEventListener('focus', loadKeyboard);
loadKeyboard();

// Screen recording: macOS ties ad-hoc grants to one build, so updates may need a reset and a fresh request.
const screen = {
  section: document.getElementById('screen'),
  permission: document.getElementById('sc-permission'),
  steps: document.getElementById('sc-steps'),
  feedback: document.getElementById('sc-feedback'),
  request: document.getElementById('sc-request'),
  note: document.getElementById('sc-note'),
};
if (chinese) {
  screen.note.innerHTML = '';
  screen.note.append('如果列表里 Vitals 已经打开但仍无法截图，说明 macOS 还保留着旧版 Vitals 的授权。请退出 Vitals，在「终端」中运行 ',
    Object.assign(document.createElement('code'), { textContent: 'tccutil reset ScreenCapture org.vitals.desktop' }),
    '，然后重新申请权限。');
}
const screenText = chinese ? { allowed: '已允许', denied: '未允许', error: '无法申请录屏权限。' }
  : { allowed: 'Allowed', denied: 'Not allowed', error: 'Could not request screen recording permission.' };

function renderScreen(allowed) {
  screen.section.hidden = false;
  screen.permission.textContent = allowed ? screenText.allowed : screenText.denied;
  screen.permission.dataset.state = allowed ? 'on' : 'off';
  screen.steps.hidden = allowed;
  screen.request.hidden = allowed;
}

const loadScreen = throttlePermissionStatus(async () => {
  try {
    const status = await window.__TAURI__.core.invoke('screen_capture_status');
    if (typeof status?.allowed === 'boolean') renderScreen(status.allowed);
  } catch {
    // Only macOS builds that expose the screen capture commands show this section.
  }
});

screen.request.addEventListener('click', async () => {
  screen.request.disabled = true;
  screen.feedback.textContent = '';
  try {
    const status = await runPermissionOperation(() => window.__TAURI__.core.invoke('request_screen_capture'));
    if (typeof status?.allowed === 'boolean') renderScreen(status.allowed);
  } catch (error) {
    screen.feedback.textContent = typeof error === 'string' ? error : screenText.error;
  } finally {
    screen.request.disabled = false;
  }
});
window.addEventListener('focus', loadScreen);
loadScreen();
