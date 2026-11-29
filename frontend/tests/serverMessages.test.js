import assert from 'node:assert/strict';
import test from 'node:test';
import { translate } from '../src/i18n/messages.js';

const en = (key) => translate('en-US', key);

test('hub and agent display names translate, monitor model names stay as reported', () => {
  assert.equal(en('内置显示器 2'), 'Built-in display 2');
  assert.equal(en('内建显示器'), 'Built-in display');
  assert.equal(en('外接显示器 1'), 'External display 1');
  assert.equal(en('DELL U2720Q'), 'DELL U2720Q');
  assert.equal(translate('zh-CN', '内置显示器 2'), '内置显示器 2');
});

test('new Mac desktop and Deck errors translate', () => {
  assert.equal(en('这台 Mac 未启用「调度中心」快捷键'), 'The "调度中心" shortcut isn\'t enabled on this Mac.');
  assert.match(en('Mac 当前无法截图，请在设备上登录并解锁桌面。'), /^This Mac can't take a screenshot/);
  assert.equal(en('找不到可调节亮度的显示器'), 'No display with adjustable brightness found.');
  assert.equal(en('未知的 Deck 动作'), 'Unknown Deck action.');
});
