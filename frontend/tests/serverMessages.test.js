import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { translate } from '../src/i18n/messages.js';
import serverEnglish from '../src/i18n/server-en-US.js';

const en = (key) => translate('en-US', key);

test('the English server message catalog has no duplicate keys', () => {
  const source = readFileSync(new URL('../src/i18n/server-en-US.js', import.meta.url), 'utf8');
  const entries = source.match(/^  (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'):/gm) ?? [];
  assert.equal(entries.length, Object.keys(serverEnglish).length, 'Each catalog entry must have a unique key');
});

test('hub and agent display names translate, monitor model names stay as reported', () => {
  assert.equal(en('内置显示器 2'), 'Built-in display 2');
  assert.equal(en('内建显示器'), 'Built-in display');
  assert.equal(en('外接显示器 1'), 'External display 1');
  assert.equal(en('DELL U2720Q'), 'DELL U2720Q');
  assert.equal(translate('zh-CN', '内置显示器 2'), '内置显示器 2');
});

test('new Mac desktop and Deck errors translate', () => {
  assert.equal(en('这台 Mac 未启用「调度中心」快捷键'), 'The Mission Control shortcut isn’t enabled on this Mac.');
  assert.match(en('Mac 当前无法截图，请在设备上登录并解锁桌面。'), /^This Mac can't take a screenshot/);
  assert.equal(en('找不到可调节亮度的显示器'), 'No display with adjustable brightness found.');
  assert.equal(en('未知的 Deck 动作'), 'Unknown Deck action.');
});

test('Mac scene and clipboard receipt details are translated', () => {
  for (const detail of [
    '无法读取场景状态', '场景指令缺少接收记录', '未能读取当前播放状态', '场景控制参数无效', '无效的播放状态',
    '播放器未确认场景动作', '场景音频参数无效', '无法写入键盘审计日志', 'macOS 未接受桌面输入',
    'Core Audio 读取 dIn  失败（-50）', 'Core Audio 设置 volm 失败（-1）', 'AppleScript 执行失败',
    '剪贴板指令无效', '剪贴板图片传输超过大小限制', '无法解码图片，仅支持 PNG、JPEG、GIF、WebP 和可解码的 HEIC',
  ]) assert.doesNotMatch(en(detail), /\p{Script=Han}/u, detail);
  assert.equal(en('audio_device_changed'), 'The default audio device changed or is no longer available.');
  assert.equal(translate('zh-CN', 'audio_device_changed'), '默认音频设备已更改或不可用。');
});
